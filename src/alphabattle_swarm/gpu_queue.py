"""Single-GPU job queue owned strictly by the Supervisor.

Enforces:
- No GPU job runs without a pre-registered hypothesis ID (`hyp_id`).
- Entrypoints must be on the deterministic allowlist (train_sft, train_ppo, build_replay_dataset, etc.).
- Researcher unit tests run under `runner` account BEFORE any training job touches the GPU.
- Minutes are debited from the researcher seat's HDE credits (unused reserved minutes refunded).
- Jobs execute strictly one at a time with a hard wall-clock timeout under the `runner` account.
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any

from alphabattle_swarm.config import SwarmConfig
from alphabattle_swarm.db import SwarmDB
from alphabattle_swarm.gates import check_entrypoint_allowlisted
from alphabattle_swarm.hde import HDEEngine
from alphabattle_swarm.sandbox import run_sandboxed


class GPUQueue:
    """Supervisor-owned single-GPU job scheduler with HDE credit accounting."""

    def __init__(self, db: SwarmDB, hde: HDEEngine, cfg: SwarmConfig) -> None:
        self.db = db
        self.hde = hde
        self.cfg = cfg

    def enqueue_job(
        self,
        *,
        seat_id: str,
        hyp_id: str,
        job_kind: str,  # 'train' | 'practice'
        entrypoint: str,
        args: list[str],
        worktree_path: str,
        time_cap_minutes: float,
    ) -> dict[str, Any]:
        if job_kind not in ("train", "practice"):
            raise ValueError(f"job_kind must be 'train' or 'practice', got {job_kind!r}")
        hyp = self.db.conn.execute("SELECT * FROM hypotheses WHERE hyp_id = ?", (hyp_id,)).fetchone()
        if hyp is None:
            raise ValueError(f"Cannot queue GPU job: unknown pre-registered hyp_id {hyp_id!r}")
        if str(hyp["seat_id"]) != seat_id:
            raise ValueError(f"Hypothesis {hyp_id} belongs to {hyp['seat_id']}, not {seat_id}")

        if not check_entrypoint_allowlisted(entrypoint, self.cfg.gates):
            raise ValueError(
                f"Entrypoint {entrypoint!r} is not on gpu_job_allowlist: {self.cfg.gates.gpu_job_allowlist}"
            )

        cap = min(float(time_cap_minutes), float(self.cfg.budgets.max_gpu_minutes_per_job))
        if cap <= 0:
            raise ValueError("time_cap_minutes must be > 0")

        if job_kind == "practice":
            # Enforce practice game cap so practice eval cannot substitute for or spam the judge
            args = list(args)
            if "--games" in args:
                idx = args.index("--games")
                if idx + 1 < len(args) and args[idx + 1].isdigit():
                    if int(args[idx + 1]) > self.cfg.budgets.max_practice_games:
                        args[idx + 1] = str(self.cfg.budgets.max_practice_games)

        reserve = round(cap * self.cfg.budgets.gpu_credit_per_minute, 4)
        self.hde.adjust_credits(seat_id, -reserve, reason="gpu_job_reserve", ref_id=hyp_id)

        job_id = f"job_{self.db.current_round():04d}_{secrets.token_hex(4)}"
        self.db.conn.execute(
            "INSERT INTO gpu_jobs "
            "(job_id, created_at, seat_id, hyp_id, job_kind, entrypoint, args_json, worktree_path, "
            " time_cap_minutes, credits_reserved, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')",
            (
                job_id,
                time.time(),
                seat_id,
                hyp_id,
                job_kind,
                entrypoint,
                json.dumps(args),
                worktree_path,
                cap,
                reserve,
            ),
        )
        self.db.conn.execute("UPDATE hypotheses SET status = 'running' WHERE hyp_id = ?", (hyp_id,))
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id=seat_id,
            event_type="gpu_job_queued",
            payload={
                "job_id": job_id,
                "hyp_id": hyp_id,
                "job_kind": job_kind,
                "entrypoint": entrypoint,
                "time_cap_minutes": cap,
                "credits_reserved": reserve,
            },
        )
        return {"job_id": job_id, "credits_reserved": reserve, "time_cap_minutes": cap, "status": "queued"}

    def run_next_job(self, *, run_unit_tests: bool = True) -> dict[str, Any] | None:
        """Pop and run the oldest queued GPU job under the restricted `runner` account."""
        row = self.db.conn.execute(
            "SELECT * FROM gpu_jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None

        job_id = str(row["job_id"])
        seat_id = str(row["seat_id"])
        wt = Path(str(row["worktree_path"]))
        cap_min = float(row["time_cap_minutes"])
        reserved = float(row["credits_reserved"])
        entrypoint = str(row["entrypoint"])
        args: list[str] = json.loads(str(row["args_json"]))
        log_dir = Path(self.cfg.paths.logs_dir) / "jobs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{job_id}.log"

        self.db.conn.execute(
            "UPDATE gpu_jobs SET status = 'running', started_at = ?, log_path = ? WHERE job_id = ?",
            (time.time(), str(log_path), job_id),
        )
        self.db.conn.commit()

        # Step 3: Supervisor runs unit tests under `runner` BEFORE anything touches the GPU!
        if run_unit_tests:
            test_res = run_sandboxed(
                [self.cfg.paths.alphabattle_python, "-m", "pytest", "-q"],
                account_role="runner",
                accounts_cfg=self.cfg.accounts,
                cwd=wt,
                timeout_s=180.0,
            )
            if test_res.returncode != 0:
                log_path.write_text(
                    f"=== UNIT TESTS FAILED BEFORE GPU ===\n{test_res.stdout}\n{test_res.stderr}",
                    encoding="utf-8",
                )
                # Charge minimal 1-minute fee and refund remainder
                charged = min(reserved, self.cfg.budgets.gpu_credit_per_minute)
                refund = max(0.0, reserved - charged)
                if refund > 0:
                    self.hde.adjust_credits(seat_id, refund, reason="gpu_job_unit_test_fail_refund", ref_id=job_id)
                self.db.conn.execute(
                    "UPDATE gpu_jobs SET status = 'failed', finished_at = ?, exit_code = ?, "
                    "credits_charged = ?, summary_json = ? WHERE job_id = ?",
                    (
                        time.time(),
                        test_res.returncode,
                        charged,
                        json.dumps({"error": "unit_tests_failed"}),
                        job_id,
                    ),
                )
                self.db.conn.commit()
                return {"job_id": job_id, "status": "failed", "error": "unit_tests_failed"}

        cmd = [self.cfg.paths.alphabattle_python, "-u", entrypoint, *args]
        res = run_sandboxed(
            cmd,
            account_role="runner",
            accounts_cfg=self.cfg.accounts,
            cwd=wt,
            timeout_s=cap_min * 60.0,
        )
        log_path.write_text(f"{res.stdout}\n--- STDERR ---\n{res.stderr}", encoding="utf-8")

        elapsed_min = max(0.1, res.elapsed_s / 60.0)
        charged = min(reserved, round(elapsed_min * self.cfg.budgets.gpu_credit_per_minute, 4))
        refund = max(0.0, round(reserved - charged, 4))
        if refund > 0:
            self.hde.adjust_credits(seat_id, refund, reason="gpu_job_unused_refund", ref_id=job_id)

        status = "killed" if res.timed_out else ("succeeded" if res.returncode == 0 else "failed")
        summary = {
            "elapsed_s": res.elapsed_s,
            "timed_out": res.timed_out,
            "returncode": res.returncode,
            "credits_charged": charged,
            "tail": res.stdout[-1000:],
        }
        self.db.conn.execute(
            "UPDATE gpu_jobs SET status = ?, finished_at = ?, exit_code = ?, "
            "credits_charged = ?, summary_json = ? WHERE job_id = ?",
            (status, time.time(), res.returncode, charged, json.dumps(summary), job_id),
        )
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id=seat_id,
            event_type="gpu_job_finished",
            payload={"job_id": job_id, "status": status, "elapsed_s": res.elapsed_s, "credits_charged": charged},
        )
        return {"job_id": job_id, "status": status, **summary}
