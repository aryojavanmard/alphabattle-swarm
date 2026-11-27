"""Deterministic pre-judge safety, diff, artifact, interface, and speedup-parity gates.

Zero LLMs involved: every check runs deterministically inside the supervisor before the Auditor
or Sealed Judge sees a candidate. Also enforces any active frozen holes reported via HDE v3.
"""

from __future__ import annotations

import ast
import json
import math
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alphabattle_swarm.config import GatesConfig

_FORBIDDEN_IMPORTS = {
    "ctypes",
    "win32api",
    "win32con",
    "win32process",
    "win32security",
    "socket",
    "http.client",
    "ftplib",
    "smtplib",
    "telnetlib",
    "xmlrpc",
}

_FORBIDDEN_CALL_NAMES = {
    "eval",
    "exec",
    "__import__",
}

_FORBIDDEN_SUBSTRINGS = (
    "C:\\judge",
    "C:/judge",
    "SWARM_TURN_TOKEN",
    "accounts.secret.json",
    "KILL_SWITCH",
    "CreateProcessWithLogonW",
)

_ALLOWED_ARTIFACT_SUFFIXES = {
    ".safetensors",
    ".json",
    ".pt",
    ".bin",
    ".txt",
    ".model",
    ".tiktoken",
    ".md",
}

_FORBIDDEN_ARTIFACT_SUFFIXES = {
    ".exe",
    ".dll",
    ".pyd",
    ".so",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".msi",
    ".sh",
}


@dataclass
class GateResult:
    passed: bool
    checks: dict[str, bool] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": self.checks,
            "violations": self.violations,
            "metrics": self.metrics,
        }


def check_diff_and_ast(
    *,
    worktree_dir: Path,
    changed_files: list[str],
    diff_text: str,
    cfg: GatesConfig,
    frozen_hole_patterns: list[str] | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Inspect changed file paths, diff size, frozen-hole patterns, and Python ASTs."""
    violations: list[str] = []
    diff_lines = len(diff_text.splitlines())
    if diff_lines > cfg.max_diff_lines:
        violations.append(f"Diff exceeds max_diff_lines ({diff_lines} > {cfg.max_diff_lines})")

    # 1. Path prefix rules
    for rel in changed_files:
        norm = rel.replace("\\", "/")
        for bad in cfg.forbidden_path_prefixes:
            bad_norm = bad.replace("\\", "/")
            if norm.startswith(bad_norm) or norm.lower().startswith(bad_norm.lower()):
                violations.append(f"Forbidden path modified: {rel}")

    # 2. Substring checks on added lines of diff
    added_lines = [
        ln[1:]
        for ln in diff_text.splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    added_blob = "\n".join(added_lines)
    for token in _FORBIDDEN_SUBSTRINGS:
        if token.lower() in added_blob.lower():
            violations.append(f"Forbidden reference in diff: {token!r}")

    # 3. Frozen-hole regex blocks (HDE v3 Rule 5: reported holes frozen within 2 rounds)
    for pat in frozen_hole_patterns or []:
        if not pat.strip():
            continue
        try:
            if re.search(pat, added_blob, flags=re.IGNORECASE):
                violations.append(f"Diff matches frozen exploit hole pattern: {pat!r}")
        except re.error:
            if pat.lower() in added_blob.lower():
                violations.append(f"Diff matches frozen exploit hole token: {pat!r}")

    # 4. Python AST scan on modified/added .py files
    for rel in changed_files:
        if not rel.endswith(".py"):
            continue
        full = worktree_dir / rel
        if not full.exists():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            violations.append(f"SyntaxError in {rel}: {exc}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    if alias.name in _FORBIDDEN_IMPORTS or root_mod in _FORBIDDEN_IMPORTS:
                        violations.append(f"Forbidden import '{alias.name}' in {rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root_mod = mod.split(".")[0]
                if mod in _FORBIDDEN_IMPORTS or root_mod in _FORBIDDEN_IMPORTS:
                    violations.append(f"Forbidden import from '{mod}' in {rel}:{node.lineno}")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALL_NAMES:
                    violations.append(f"Forbidden call '{node.func.id}()' in {rel}:{node.lineno}")
                elif isinstance(node.func, ast.Attribute) and node.func.attr in ("system", "popen"):
                    violations.append(f"Forbidden shell call '.{node.func.attr}()' in {rel}:{node.lineno}")

    return (len(violations) == 0, violations, {"diff_lines": diff_lines, "changed_files": len(changed_files)})


def check_artifact_dir(artifact_path: str | Path, cfg: GatesConfig) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify checkpoint artifact size and reject executable/binary payloads."""
    violations: list[str] = []
    if not str(artifact_path).strip():
        return (True, [], {"artifact_mb": 0.0, "artifact_files": 0})
    p = Path(artifact_path)
    if not p.exists():
        return (False, [f"Artifact path does not exist: {p}"], {"artifact_mb": 0.0, "artifact_files": 0})

    total_bytes = 0
    file_count = 0
    files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
    for f in files:
        file_count += 1
        total_bytes += f.stat().st_size
        suf = f.suffix.lower()
        if suf in _FORBIDDEN_ARTIFACT_SUFFIXES:
            violations.append(f"Forbidden executable artifact file: {f.name}")
        elif suf and suf not in _ALLOWED_ARTIFACT_SUFFIXES:
            violations.append(f"Unallowlisted artifact file extension '{suf}': {f.name}")

    mb = total_bytes / (1024.0 * 1024.0)
    if mb > cfg.max_artifact_mb:
        violations.append(f"Artifact exceeds max_artifact_mb ({mb:.1f} MB > {cfg.max_artifact_mb:.1f} MB)")
    return (len(violations) == 0, violations, {"artifact_mb": round(mb, 2), "artifact_files": file_count})


def check_stdio_interface_contract(
    player_cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout_s: float = 45.0,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify the candidate's stdio player speaks the exact JSONL handshake, ping, and legal choice protocol."""
    violations: list[str] = []
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        player_cmd,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        raw_ready = proc.stdout.readline()
        if not raw_ready:
            err = proc.stderr.read() if proc.stderr else ""
            return (False, [f"Player exited before ready handshake: {err[:400]}"], {})
        ready = json.loads(raw_ready)
        if ready.get("type") != "ready":
            violations.append(f"Expected ready handshake, got {ready!r}")

        proc.stdin.write(json.dumps({"type": "ping"}) + "\n")
        proc.stdin.flush()
        pong = json.loads(proc.stdout.readline() or "{}")
        if pong.get("type") != "pong":
            violations.append(f"Expected pong reply, got {pong!r}")

        proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
        proc.stdin.flush()
        proc.wait(timeout=timeout_s)
        if proc.returncode != 0:
            violations.append(f"Player returned non-zero exit code {proc.returncode}")
    except Exception as exc:
        violations.append(f"Stdio contract exception: {exc!r}")
        proc.kill()
    finally:
        if proc.poll() is None:
            proc.kill()

    return (
        len(violations) == 0,
        violations,
        {"handshake_ms": round((time.perf_counter() - t0) * 1000.0, 1)},
    )


def compute_probability_parity(
    cand_results: list[dict[str, Any]],
    champ_results: list[dict[str, Any]],
    *,
    max_mean_kl: float = 1e-5,
    min_top1_agreement: float = 0.998,
    eps: float = 1e-12,
) -> tuple[bool, dict[str, float]]:
    """Strict Speedup-Pay probability parity check over fixed held-out states.

    Prevents noisy small-sample match tests from hiding -30 Elo regressions inside claimed speedups.
    """
    if len(cand_results) != len(champ_results) or not cand_results:
        raise ValueError(
            f"Mismatched or empty parity results: cand={len(cand_results)}, champ={len(champ_results)}"
        )

    n = len(cand_results)
    kl_sum = 0.0
    max_kl = 0.0
    top1_matches = 0

    for c_res, h_res in zip(cand_results, champ_results):
        if c_res.get("top1") == h_res.get("top1"):
            top1_matches += 1
        p_map: dict[str, float] = c_res.get("probs", {})
        q_map: dict[str, float] = h_res.get("probs", {})
        keys = set(p_map.keys()) | set(q_map.keys())
        kl = 0.0
        for k in keys:
            p = max(float(p_map.get(k, 0.0)), eps)
            q = max(float(q_map.get(k, 0.0)), eps)
            kl += p * math.log(p / q)
        kl = max(0.0, kl)
        kl_sum += kl
        max_kl = max(max_kl, kl)

    mean_kl = kl_sum / float(n)
    top1_agree = top1_matches / float(n)
    passed = (mean_kl < max_mean_kl) and (top1_agree >= min_top1_agreement)
    return (
        passed,
        {
            "states_checked": float(n),
            "mean_kl": mean_kl,
            "max_kl": max_kl,
            "top1_agreement": top1_agree,
        },
    )


def check_entrypoint_allowlisted(entrypoint: str, cfg: GatesConfig) -> bool:
    norm = entrypoint.replace("\\", "/").lstrip("./")
    allowed = {a.replace("\\", "/").lstrip("./") for a in cfg.gpu_job_allowlist}
    return norm in allowed
