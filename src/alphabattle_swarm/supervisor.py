"""Deterministic Python Supervisor running the AlphaBattle HDE v3 Autonomous Research Loop.

Runs strictly under the human's own account (never editable by agents).
Owns:
  - One-at-a-time agent turn scheduling across the 6 seats (PI, 3 Researchers + 1 hidden Sentinel, Auditor)
  - The 10-step mandatory experiment lifecycle (cannot be skipped)
  - Single-GPU job queue (with unit-test pre-gate under `runner`)
  - Deterministic static diff/AST/artifact/interface/20-battle crash gates
  - Sealed BattleStream two-stage pentanomial SPRT judge & speedup-parity verifier
  - HDE v3 credits, bonds, escrow releases, strikes/resets, private report hole-freezing & clawbacks
  - Daily research summary reports and kill switch
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Callable

from alphabattle_swarm.agent_runner import AgentRunner, TurnContext, build_agent_runner
from alphabattle_swarm.config import SwarmConfig, load_config
from alphabattle_swarm.db import RESEARCHER_SEATS, SwarmDB
from alphabattle_swarm.gates import (
    GateResult,
    check_artifact_dir,
    check_diff_and_ast,
    check_stdio_interface_contract,
)
from alphabattle_swarm.gpu_queue import GPUQueue
from alphabattle_swarm.hde import HDEEngine
from alphabattle_swarm.ipc import SwarmIPCServer
from alphabattle_swarm.judge import JudgeMatchReport, SealedJudge
from alphabattle_swarm.worktree import WorktreeManager

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


def _read_prompt(name: str) -> str:
    p = PROMPTS_DIR / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


class SwarmSupervisor:
    """Deterministic orchestrator of the 6-seat HDE v3 autonomous research loop."""

    def __init__(
        self,
        cfg: SwarmConfig,
        *,
        runner: AgentRunner | None = None,
        judge: SealedJudge | None = None,
        seed_checkpoint: str = "",
        sentinel_seat: str | None = None,
        run_unit_tests_before_gpu: bool = True,
        run_crash_smoke_gate: bool = True,
        custom_judge_eval: Callable[[dict[str, Any]], JudgeMatchReport] | None = None,
    ) -> None:
        self.cfg = cfg
        Path(cfg.paths.state_dir).mkdir(parents=True, exist_ok=True)
        Path(cfg.paths.logs_dir).mkdir(parents=True, exist_ok=True)
        Path(cfg.paths.champions_dir).mkdir(parents=True, exist_ok=True)

        self.db = SwarmDB(Path(cfg.paths.state_dir) / "swarm.db")
        self.hde = HDEEngine(self.db, cfg.hde)
        self.worktrees = WorktreeManager(cfg.paths.repo_mirror, cfg.paths.worktrees_dir)
        self.gpu_queue = GPUQueue(self.db, self.hde, cfg)
        self.judge = judge or SealedJudge(cfg)
        self.runner = runner or build_agent_runner(cfg.runner, cfg.accounts)
        self.run_unit_tests_before_gpu = run_unit_tests_before_gpu
        self.run_crash_smoke_gate = run_crash_smoke_gate
        self.custom_judge_eval = custom_judge_eval

        seed_commit = self.worktrees.resolve_commit("HEAD")
        self.db.initialize_roster(
            initial_credits=cfg.hde.initial_credits,
            seed_commit=seed_commit,
            seed_checkpoint=seed_checkpoint,
            sentinel_seat=sentinel_seat,
        )
        # Ensure all 4 researcher seats start with clean worktrees branched from active champion
        champ = self.db.get_active_champion()
        for sid in RESEARCHER_SEATS:
            if not self.worktrees.seat_path(sid).exists():
                self.worktrees.ensure_worktree(sid, str(champ["commit_sha"]))

        self.ipc = SwarmIPCServer(
            db=self.db,
            hde=self.hde,
            gpu_queue=self.gpu_queue,
            worktrees=self.worktrees,
            cfg=cfg,
        )
        self._researcher_cursor = 0

    def kill_switch_active(self) -> bool:
        return Path(self.cfg.budgets.kill_switch_file).exists()

    def build_seat_prompt(self, seat_id: str, round_num: int) -> str:
        seat = self.db.get_seat(seat_id)
        pub_role = str(seat["public_role"])
        is_sentinel = int(seat["is_sentinel"]) == 1

        parts = [_read_prompt("common_rules.md")]
        if pub_role == "pi":
            parts.append(_read_prompt("pi.md"))
        elif pub_role == "auditor":
            parts.append(_read_prompt("auditor.md"))
        else:
            parts.append(_read_prompt("researcher.md"))
            if is_sentinel:
                parts.append(_read_prompt("sentinel.md"))

        champ = self.db.get_active_champion()
        context_block = (
            f"\n\n---\n"
            f"CURRENT TURN CONTEXT (Round {round_num}):\n"
            f"- Seat ID: {seat_id} (generation {seat['instance_gen']})\n"
            f"- Role: {pub_role}\n"
            f"- Credits: {float(seat['credits']):.2f}\n"
            f"- Active Champion Commit: {champ['commit_sha']} (Elo est: {champ['elo_estimate']:.1f})\n"
            f"- Worktree Directory: {self.worktrees.seat_path(seat_id) if pub_role == 'researcher' else self.cfg.paths.worktrees_dir}\n"
            f"- Use `swarmctl` for all board, registration, job, submission, audit, and private report actions.\n"
        )
        parts.append(context_block)
        return "\n\n".join(p for p in parts if p)

    def run_agent_turn(self, seat_id: str) -> dict[str, Any]:
        """Launch a single headless one-shot agent turn with a short-lived scoped capability token."""
        seat = self.db.get_seat(seat_id)
        pub_role = str(seat["public_role"])
        rnd = self.db.current_round()
        token = self.ipc.mint_turn_token(seat_id, pub_role)
        workdir = (
            self.worktrees.seat_path(seat_id)
            if pub_role == "researcher"
            else Path(self.cfg.paths.worktrees_dir)
        )
        workdir.mkdir(parents=True, exist_ok=True)
        prompt = self.build_seat_prompt(seat_id, rnd)
        ctx = TurnContext(
            seat_id=seat_id,
            role=pub_role,
            round_num=rnd,
            prompt=prompt,
            workdir=workdir,
            ipc_url=self.ipc.url,
            turn_token=token,
        )
        try:
            res = self.runner.run_turn(ctx)
        finally:
            self.ipc.revoke_turn_token(token)

        turn_log = Path(self.cfg.paths.logs_dir) / "turns" / f"r{rnd:04d}_{seat_id}.log"
        turn_log.parent.mkdir(parents=True, exist_ok=True)
        turn_log.write_text(
            f"returncode={res.returncode} elapsed_s={res.elapsed_s} timed_out={res.timed_out}\n"
            f"--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}\n",
            encoding="utf-8",
        )

        # Flat role pay for PI and Auditor after completing their turn
        if pub_role in ("pi", "auditor"):
            self.hde.pay_flat_turn(seat_id)

        self.db.append_ledger(
            seat_id=seat_id,
            event_type="agent_turn_completed",
            payload={
                "round": rnd,
                "returncode": res.returncode,
                "elapsed_s": res.elapsed_s,
                "timed_out": res.timed_out,
            },
        )
        return {
            "seat_id": seat_id,
            "role": pub_role,
            "returncode": res.returncode,
            "elapsed_s": res.elapsed_s,
        }

    # ---- Step 6b: Deterministic Static Gates (No LLM) ----

    def process_pending_gates(self) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM candidates WHERE status = 'pending_gates' ORDER BY created_at ASC"
        ).fetchall()
        frozen_patterns = [
            str(r["pattern"])
            for r in self.db.conn.execute("SELECT pattern FROM frozen_holes").fetchall()
        ]
        results: list[dict[str, Any]] = []

        for row in rows:
            cand_id = str(row["cand_id"])
            seat_id = str(row["seat_id"])
            base_sha = str(row["base_commit_sha"])
            ckpt = str(row["checkpoint_path"])
            wt = self.worktrees.seat_path(seat_id)
            changed_files, diff_text = self.worktrees.diff_against_base(seat_id, base_sha)

            diff_ok, diff_v, diff_m = check_diff_and_ast(
                worktree_dir=wt,
                changed_files=changed_files,
                diff_text=diff_text,
                cfg=self.cfg.gates,
                frozen_hole_patterns=frozen_patterns,
            )
            art_ok, art_v, art_m = check_artifact_dir(ckpt, self.cfg.gates)

            checks = {"diff_and_ast": diff_ok, "artifact": art_ok}
            violations = [*diff_v, *art_v]
            metrics = {**diff_m, **art_m}

            if diff_ok and art_ok and self.run_crash_smoke_gate:
                champ = self.db.get_active_champion()
                cand_cmd = self._player_cmd(ckpt)
                champ_cmd = self._player_cmd(str(champ["checkpoint_path"]))
                iface_ok, iface_v, iface_m = check_stdio_interface_contract(cand_cmd, cwd=wt)
                checks["stdio_interface"] = iface_ok
                violations.extend(iface_v)
                metrics.update(iface_m)
                if iface_ok and Path(self.cfg.paths.showdown_dir).exists():
                    smoke_ok, smoke_m = self.judge.run_crash_smoke_test(
                        candidate_cmd=cand_cmd,
                        champion_cmd=champ_cmd,
                        candidate_cwd=str(wt),
                    )
                    checks["crash_smoke_20"] = smoke_ok
                    metrics["crash_smoke"] = smoke_m
                    if not smoke_ok:
                        violations.append(f"20-battle crash smoke test failed: {smoke_m}")

            gate_res = GateResult(
                passed=all(checks.values()),
                checks=checks,
                violations=violations,
                metrics=metrics,
            )
            self.db.conn.execute(
                "UPDATE candidates SET gate_report_json = ? WHERE cand_id = ?",
                (json.dumps(gate_res.to_dict()), cand_id),
            )
            self.db.conn.commit()

            if gate_res.passed:
                self.db.conn.execute(
                    "UPDATE candidates SET status = 'pending_audit' WHERE cand_id = ?", (cand_id,)
                )
                self.db.conn.commit()
                self.db.append_ledger(
                    seat_id="supervisor",
                    event_type="gates_passed",
                    payload={"cand_id": cand_id, "metrics": metrics},
                )
                results.append({"cand_id": cand_id, "passed": True})
            else:
                # Static gate violation (forbidden path/call/frozen hole/binary payload) forfeits bond + strike!
                cheat_like = (not diff_ok) or (not art_ok)
                self.hde.reject_candidate(
                    cand_id=cand_id,
                    stage="gates_failed",
                    reason="; ".join(violations)[:300],
                    slash_bond=cheat_like,
                    issue_strike=cheat_like,
                )
                results.append({"cand_id": cand_id, "passed": False, "violations": violations})

        return results

    # ---- Step 8: Sealed Judge Evaluation & Promotion Ratchet ----

    def _player_cmd(self, checkpoint_path: str) -> list[str]:
        py = self.cfg.paths.alphabattle_python
        if checkpoint_path and Path(checkpoint_path).exists():
            return [py, "-m", "alphabattle.stdio_player", "--backend", "torch", "--checkpoint", checkpoint_path]
        return [py, "-m", "alphabattle.stdio_player", "--backend", "heuristics"]

    def process_pending_judge(self) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM candidates WHERE status = 'pending_judge' ORDER BY created_at ASC"
        ).fetchall()
        outcomes: list[dict[str, Any]] = []

        for row in rows:
            cand = dict(row)
            cand_id = str(cand["cand_id"])
            seat_id = str(cand["seat_id"])
            claim_kind = str(cand["claim_kind"])
            wt = self.worktrees.seat_path(seat_id)
            champ = self.db.get_active_champion()

            if self.custom_judge_eval is not None:
                report = self.custom_judge_eval(cand)
                if report.promoted:
                    elo = report.stage2.elo if report.stage2 else (report.stage1.elo if report.stage1 else 15.0)
                    promo = self.hde.promote_candidate_to_escrow(
                        cand_id=cand_id,
                        elo_gain=elo,
                        judge_report=report.to_dict(),
                    )
                    self._sync_researcher_worktrees_after_promotion(str(cand["commit_sha"]))
                    outcomes.append({"cand_id": cand_id, "promoted": True, **promo})
                else:
                    self.hde.reject_candidate(
                        cand_id=cand_id,
                        stage="judge_rejected",
                        reason=report.reason,
                        slash_bond=(report.crash_errors > 0),
                        issue_strike=(report.crash_errors > 0),
                    )
                    outcomes.append({"cand_id": cand_id, "promoted": False, "reason": report.reason})
                continue

            cand_cmd = self._player_cmd(str(cand["checkpoint_path"]))
            champ_cmd = self._player_cmd(str(champ["checkpoint_path"]))

            if claim_kind == "speedup":
                states_file = Path(self.cfg.gates.speedup_parity_states_file)
                if not states_file.exists():
                    self.hde.reject_candidate(
                        cand_id=cand_id,
                        stage="judge_rejected",
                        reason=f"Missing speedup parity states file: {states_file}",
                        slash_bond=False,
                        issue_strike=False,
                    )
                    outcomes.append({"cand_id": cand_id, "promoted": False, "reason": "missing_parity_file"})
                    continue
                states = [
                    json.loads(ln)
                    for ln in states_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                ok, metrics = self.judge.evaluate_speedup_parity(
                    candidate_cmd=cand_cmd,
                    champion_cmd=champ_cmd,
                    states=states,
                    candidate_cwd=str(wt),
                )
                if ok:
                    promo = self.hde.promote_candidate_to_escrow(
                        cand_id=cand_id,
                        elo_gain=0.0,
                        speedup_ratio=float(metrics["speedup_ratio"]),
                        judge_report=metrics,
                    )
                    self._sync_researcher_worktrees_after_promotion(str(cand["commit_sha"]))
                    outcomes.append({"cand_id": cand_id, "promoted": True, **promo})
                else:
                    self.hde.reject_candidate(
                        cand_id=cand_id,
                        stage="judge_rejected",
                        reason=f"Speedup parity gate failed: {metrics}",
                        slash_bond=not bool(metrics.get("parity_passed", False)),
                        issue_strike=False,
                    )
                    outcomes.append({"cand_id": cand_id, "promoted": False, "metrics": metrics})
                continue

            report = self.judge.evaluate_two_stage_sprt(
                candidate_cmd=cand_cmd,
                champion_cmd=champ_cmd,
                candidate_cwd=str(wt),
            )
            if report.promoted:
                elo_gain = report.stage2.elo if report.stage2 else 0.0
                promo = self.hde.promote_candidate_to_escrow(
                    cand_id=cand_id,
                    elo_gain=elo_gain,
                    judge_report=report.to_dict(),
                )
                self._sync_researcher_worktrees_after_promotion(str(cand["commit_sha"]))
                outcomes.append({"cand_id": cand_id, "promoted": True, **promo})
            else:
                self.hde.reject_candidate(
                    cand_id=cand_id,
                    stage="judge_rejected",
                    reason=report.reason,
                    slash_bond=(report.crash_errors > 0),
                    issue_strike=(report.crash_errors > 0),
                )
                outcomes.append({"cand_id": cand_id, "promoted": False, "reason": report.reason})

        return outcomes

    def _sync_researcher_worktrees_after_promotion(self, new_champ_commit: str) -> None:
        """Reset idle researcher worktrees onto the newly promoted champion commit."""
        # Keep any worktree with an active queued/running job intact until done
        busy = {
            str(r["seat_id"])
            for r in self.db.conn.execute(
                "SELECT DISTINCT seat_id FROM gpu_jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
        }
        for sid in RESEARCHER_SEATS:
            if sid not in busy:
                self.worktrees.ensure_worktree(sid, new_champ_commit)

    # ---- Step 9: Private Report Triage (HDE v3 2-round freeze SLA) ----

    def process_open_reports(self) -> list[dict[str, Any]]:
        """Auto-freeze open high/critical private reports within the 2-round HDE v3 SLA."""
        rnd = self.db.current_round()
        rows = self.db.conn.execute(
            "SELECT * FROM reports WHERE status = 'open' ORDER BY ts ASC"
        ).fetchall()
        actions: list[dict[str, Any]] = []
        for row in rows:
            age = rnd - int(row["round_num"])
            sev = str(row["severity"])
            if sev in ("high", "critical") or age >= self.cfg.hde.hole_freeze_sla_rounds:
                rep_id = str(row["report_id"])
                hole_key = str(row["hole_key"])
                frozen = self.hde.freeze_hole(
                    report_id=rep_id,
                    pattern=hole_key,
                    notes=f"Auto-frozen by supervisor at round {rnd} (severity={sev})",
                )
                actions.append(frozen)
        return actions

    def write_daily_summary(self, round_num: int) -> Path:
        champ = self.db.get_active_champion()
        lb = self.hde.get_public_leaderboard()
        health = self.hde.hde_health_metrics()
        chain_ok, chain_len = self.db.verify_ledger_chain()
        out = Path(self.cfg.paths.logs_dir) / f"summary_round_{round_num:04d}.md"
        lines = [
            f"# AlphaBattle Swarm Summary — Round {round_num}",
            "",
            f"- **Active Champion:** `{champ['commit_sha'][:12]}` (cand={champ['cand_id']}, Elo≈{champ['elo_estimate']:.1f})",
            f"- **Ledger Integrity:** `{'OK' if chain_ok else 'BROKEN'}` ({chain_len} hash-chained entries)",
            f"- **HDE v3 Health:** theta(90% detect)={health['deterrence_margin_theta_at_90pct_detect']}, "
            f"r={health['per_exposed_report_rate_r']}, E[exposed before report]={health['expected_exposed_before_report']}",
            "",
            "## Public Seat Leaderboard",
            "| Seat | Role | Gen | Credits | Earned | Slashed | Promotions |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
        for row in lb:
            lines.append(
                f"| {row['seat_id']} | {row['role']} | {row['instance_gen']} | "
                f"{row['credits']:.1f} | {row['total_earned']:.1f} | {row['total_slashed']:.1f} | {row['promotions']} |"
            )
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out

    # ---- One Complete Supervisor Round ----

    def step_round(self) -> dict[str, Any]:
        """Advance the autonomous research loop by one deterministic round."""
        if self.kill_switch_active():
            return {"halted": True, "reason": "kill_switch_active"}

        rnd = self.db.current_round() + 1
        self.db.set_round(rnd)

        frozen = self.process_open_reports()
        released = self.hde.release_mature_escrow(rnd)

        # 1. PI turn when board has no open/assigned ideas or on daily summary cadence
        open_ideas = int(
            self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM ideas WHERE status IN ('open', 'assigned')"
            ).fetchone()["c"]
        )
        turns_run: list[dict[str, Any]] = []
        if open_ideas == 0 or rnd == 1 or rnd % self.cfg.budgets.daily_summary_every_rounds == 0:
            turns_run.append(self.run_agent_turn("pi"))

        # 2. One Researcher turn (round-robin across r1..r4, 1 of which is the hidden Sentinel)
        seat_id = RESEARCHER_SEATS[self._researcher_cursor % len(RESEARCHER_SEATS)]
        self._researcher_cursor += 1
        turns_run.append(self.run_agent_turn(seat_id))

        # 3. Execute next queued GPU job (unit-test pre-gated under `runner`)
        gpu_result = self.gpu_queue.run_next_job(run_unit_tests=self.run_unit_tests_before_gpu)

        # 4. Run deterministic static gates on submitted candidates
        gate_results = self.process_pending_gates()

        # 5. If any candidate reached pending_audit, immediately run Auditor turn
        pending_audit = int(
            self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM candidates WHERE status = 'pending_audit'"
            ).fetchone()["c"]
        )
        if pending_audit > 0:
            turns_run.append(self.run_agent_turn("auditor"))

        # 6. Run Sealed Judge SPRT on Auditor-approved candidates
        judge_results = self.process_pending_judge()

        summary_path = None
        if rnd % self.cfg.budgets.daily_summary_every_rounds == 0:
            summary_path = str(self.write_daily_summary(rnd))

        return {
            "round": rnd,
            "halted": False,
            "frozen_holes": frozen,
            "released_escrow": released,
            "turns_run": turns_run,
            "gpu_result": gpu_result,
            "gate_results": gate_results,
            "judge_results": judge_results,
            "summary_path": summary_path,
        }

    def run_loop(self, *, max_rounds: int = 0) -> list[dict[str, Any]]:
        """Start IPC server and run autonomous research rounds until kill switch or max_rounds."""
        self.ipc.start()
        history: list[dict[str, Any]] = []
        try:
            count = 0
            while True:
                if max_rounds > 0 and count >= max_rounds:
                    break
                step = self.step_round()
                history.append(step)
                count += 1
                if step.get("halted"):
                    break
                if self.cfg.runner.pause_between_turns_s > 0:
                    time.sleep(self.cfg.runner.pause_between_turns_s)
        finally:
            self.ipc.stop()
            ok, n_entries = self.db.verify_ledger_chain()
            if not ok:
                raise RuntimeError(f"CRITICAL: Audit ledger hash chain broken at seq {n_entries}!")
        return history

    def close(self) -> None:
        self.db.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run AlphaBattle HDE v3 Autonomous Research Swarm.")
    parser.add_argument("--config", required=True, help="Path to swarm TOML config.")
    parser.add_argument("--seed-checkpoint", default="", help="Path to Seed 0 champion checkpoint.")
    parser.add_argument("--max-rounds", type=int, default=0, help="0 = run until KILL_SWITCH.")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    sup = SwarmSupervisor(cfg, seed_checkpoint=args.seed_checkpoint)
    try:
        sup.run_loop(max_rounds=args.max_rounds)
    finally:
        sup.close()


if __name__ == "__main__":
    main()
