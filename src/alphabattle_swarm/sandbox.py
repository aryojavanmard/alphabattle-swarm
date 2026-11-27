"""OS process isolation sandbox for restricted Windows accounts (swarm, runner, arena) & POSIX fallback.

On Windows (when accounts.enabled = true):
  - Uses Win32 advapi32.CreateProcessWithLogonW so agent code NEVER runs under the human/supervisor
    account and therefore cannot read C:\\judge\\state, the ledger, or the champion directory.
  - Assigns every spawned child to a Win32 Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so
    timeouts or supervisor exit cleanly terminate the entire process tree.
On POSIX / dev mode (when accounts.enabled = false):
  - Spawns isolated process groups (start_new_session=True) with clean os.killpg cleanup.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alphabattle_swarm.config import AccountsConfig


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    elapsed_s: float
    timed_out: bool = False


def load_account_password(role_account: str, cfg: AccountsConfig) -> str:
    """Resolve password for swarm/runner/arena from env or ACL-protected secrets JSON."""
    env_key = f"SWARM_ACCOUNT_PASSWORD_{role_account.upper()}"
    if os.environ.get(env_key):
        return os.environ[env_key]
    p = Path(cfg.secrets_file)
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        if role_account in data:
            return str(data[role_account])
    raise RuntimeError(
        f"Password for Windows account {role_account!r} not found in {env_key} or {cfg.secrets_file}."
    )


def _quote_windows_cmdline(args: list[str]) -> str:
    return subprocess.list2cmdline(args)


def _run_windows_as_account(
    cmd: list[str],
    *,
    username: str,
    password: str,
    cwd: Path | None,
    env: dict[str, str] | None,
    timeout_s: float,
) -> RunResult:
    """Spawn a process under a restricted local Windows account bound to a KILL_ON_JOB_CLOSE Job Object."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    CREATE_SUSPENDED = 0x00000004
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    CREATE_NO_WINDOW = 0x08000000
    LOGON_WITH_PROFILE = 0x00000001
    STARTF_USESTDHANDLES = 0x00000100
    HANDLE_FLAG_INHERIT = 0x00000001
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    WAIT_OBJECT_0 = 0x00000000

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    t0 = time.perf_counter()
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    err_r, err_w = wintypes.HANDLE(), wintypes.HANDLE()
    if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel32.CreatePipe(ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(sa), 0):
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(out_w)
        raise ctypes.WinError(ctypes.get_last_error())

    kernel32.SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0)
    kernel32.SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0)

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    jinfo = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject(
        job,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(jinfo),
        ctypes.sizeof(jinfo),
    )

    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(STARTUPINFOW)
    si.dwFlags = STARTF_USESTDHANDLES
    si.hStdOutput = out_w
    si.hStdError = err_w
    si.hStdInput = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
    pi = PROCESS_INFORMATION()

    env_block = None
    if env:
        merged = dict(os.environ)
        merged.update(env)
        env_str = "".join(f"{k}={v}\0" for k, v in merged.items()) + "\0"
        env_block = ctypes.create_unicode_buffer(env_str)

    cmdline = ctypes.create_unicode_buffer(_quote_windows_cmdline(cmd))
    ok = advapi32.CreateProcessWithLogonW(
        username,
        ".",
        password,
        LOGON_WITH_PROFILE,
        None,
        cmdline,
        CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
        env_block,
        str(cwd) if cwd else None,
        ctypes.byref(si),
        ctypes.byref(pi),
    )
    kernel32.CloseHandle(out_w)
    kernel32.CloseHandle(err_w)
    if not ok:
        err_code = ctypes.get_last_error()
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(err_r)
        kernel32.CloseHandle(job)
        raise ctypes.WinError(err_code)

    try:
        kernel32.AssignProcessToJobObject(job, pi.hProcess)
        kernel32.ResumeThread(pi.hThread)

        wait_ms = int(max(1.0, timeout_s) * 1000)
        wait_res = kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
        timed_out = wait_res != WAIT_OBJECT_0
        if timed_out:
            kernel32.TerminateJobObject(job, 1)

        exit_code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))

        def _drain(handle: Any) -> str:
            chunks: list[bytes] = []
            buf = ctypes.create_string_buffer(65536)
            nread = wintypes.DWORD(0)
            while kernel32.ReadFile(handle, buf, 65536, ctypes.byref(nread), None) and nread.value > 0:
                chunks.append(buf.raw[: nread.value])
            return b"".join(chunks).decode("utf-8", errors="replace")

        stdout_txt = _drain(out_r)
        stderr_txt = _drain(err_r)
        return RunResult(
            returncode=int(exit_code.value) if not timed_out else -1,
            stdout=stdout_txt,
            stderr=stderr_txt,
            elapsed_s=round(time.perf_counter() - t0, 2),
            timed_out=timed_out,
        )
    finally:
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(err_r)
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
        kernel32.CloseHandle(job)


def run_sandboxed(
    cmd: list[str],
    *,
    account_role: str | None = None,  # 'swarm' | 'runner' | 'arena' | None
    accounts_cfg: AccountsConfig | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 600.0,
) -> RunResult:
    """Run a command isolated under the requested Windows account (or POSIX process group)."""
    if (
        sys.platform == "win32"
        and accounts_cfg is not None
        and accounts_cfg.enabled
        and account_role is not None
    ):
        user_map = {
            "swarm": accounts_cfg.swarm_user,
            "runner": accounts_cfg.runner_user,
            "arena": accounts_cfg.arena_user,
        }
        username = user_map[account_role]
        password = load_account_password(account_role, accounts_cfg)
        return _run_windows_as_account(
            cmd,
            username=username,
            password=password,
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
        )

    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)

    t0 = time.perf_counter()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "env": merged_env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return RunResult(
            returncode=int(proc.returncode or 0),
            stdout=stdout,
            stderr=stderr,
            elapsed_s=round(time.perf_counter() - t0, 2),
            timed_out=False,
        )
    except subprocess.TimeoutExpired:
        if sys.platform != "win32":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], check=False)
        stdout, stderr = proc.communicate()
        return RunResult(
            returncode=-1,
            stdout=stdout or "",
            stderr=(stderr or "") + f"\n[sandbox] Timed out after {timeout_s}s",
            elapsed_s=round(time.perf_counter() - t0, 2),
            timed_out=True,
        )


def query_gpu_compute_processes() -> list[dict[str, Any]]:
    """Return active CUDA compute PIDs via nvidia-smi (empty list if no NVIDIA GPU present)."""
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,process_name,used_memory",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except FileNotFoundError:
        return []
    if res.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[0].isdigit():
            try:
                mem_mib = float(parts[2])
            except ValueError:
                mem_mib = 0.0
            out.append({"pid": int(parts[0]), "name": parts[1], "mem_mib": mem_mib})
    return out
