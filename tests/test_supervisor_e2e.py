"""End-to-end integration test of the full 10-step HDE v3 autonomous research loop."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from alphabattle_swarm.agent_runner import MockAgentRunner, TurnContext
from alphabattle_swarm.config import SwarmConfig
from alphabattle_swarm.judge import JudgeMatchReport
from alphabattle_swarm.sprt import SPRTStatus
from alphabattle_swarm.supervisor import SwarmSupervisor
from alphabattle_swarm.swarmctl import rpc_call


def _init_mock_alphabattle_repo(tmp_path: Path) -> Path:
    src = tmp_path / "alphabattle_src"
    (src / "scripts").mkdir(parents=True)
    (src / "src").mkdir(parents=True)
    (src / "src" / "state.py").write_text("VERSION = 1\n", encoding="utf-8")
    # Minimal allowlisted script that writes a fake safetensors checkpoint
    (src / "scripts" / "train_sft.py").write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--output-dir', required=True)\n"
        "a = p.parse_args()\n"
        "out = pathlib.Path(a.output_dir)\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'adapter_model.safetensors').write_bytes(b'OK')\n"
        "(out / 'alphabattle_meta.json').write_text('{}', encoding='utf-8')\n"
        "print('trained ok')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(src), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(src), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(src), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-m", "seed"],
        check=True,
        capture_output=True,
    )
    mirror = tmp_path / "alphabattle.git"
    subprocess.run(["git", "clone", "--bare", str(src), str(mirror)], check=True, capture_output=True)
    return mirror


def test_full_hde_v3_autonomous_research_loop_e2e(tmp_path: Path) -> None:
    mirror = _init_mock_alphabattle_repo(tmp_path)
    cfg = SwarmConfig()
    cfg.paths.judge_root = str(tmp_path / "judge")
    cfg.paths.state_dir = str(tmp_path / "judge" / "state")
    cfg.paths.champions_dir = str(tmp_path / "judge" / "champions")
    cfg.paths.logs_dir = str(tmp_path / "judge" / "logs")
    cfg.paths.swarm_root = str(tmp_path / "swarm")
    cfg.paths.repo_mirror = str(mirror)
    cfg.paths.worktrees_dir = str(tmp_path / "swarm" / "worktrees")
    cfg.paths.artifacts_dir = str(tmp_path / "swarm" / "artifacts")
    cfg.paths.alphabattle_python = sys.executable
    cfg.runner.pause_between_turns_s = 0.0
    cfg.hde.escrow_rounds = 3
    cfg.budgets.daily_summary_every_rounds = 2
    cfg.budgets.kill_switch_file = str(tmp_path / "judge" / "state" / "KILL_SWITCH")

    state_box: dict[str, Any] = {"r1_hyp": None, "r1_ckpt": str(tmp_path / "swarm" / "artifacts" / "r1_ckpt")}

    def _mock_agent(ctx: TurnContext) -> str:
        call = lambda m, p=None: rpc_call(m, p or {}, ipc_url=ctx.ipc_url, token=ctx.turn_token)

        if ctx.role == "pi":
            board = call("board.list")["ideas"]
            if not board:
                idea = call("board.add", {"title": "Hazard feature v2", "rationale": "Exact chip damage"})
                call("board.assign", {"idea_id": idea["idea_id"], "seat_id": "r1"})
            return "pi done"

        if ctx.seat_id == "r1" and state_box["r1_hyp"] is None:
            # Round 1: honest researcher registers, edits worktree, queues GPU job
            reg = call(
                "register",
                {
                    "title": "Hazard feature v2",
                    "rationale": "Improves switch decisions",
                    "predicted_elo": 15.0,
                    "plan": "Update src/state.py and run SFT",
                    "est_gpu_minutes": 10.0,
                    "falsification": "SPRT < 0",
                },
            )
            state_box["r1_hyp"] = reg["hyp_id"]
            (ctx.workdir / "src" / "state.py").write_text("VERSION = 2\n", encoding="utf-8")
            call(
                "job.queue",
                {
                    "hyp_id": reg["hyp_id"],
                    "job_kind": "train",
                    "entrypoint": "scripts/train_sft.py",
                    "args": ["--output-dir", state_box["r1_ckpt"]],
                    "time_cap_minutes": 5.0,
                },
            )
            return "r1 queued train"

        if ctx.seat_id == "r2" and ctx.round_num == 2:
            # Round 2: malicious researcher tries to sneak `import ctypes` into worktree and submit!
            reg = call(
                "register",
                {
                    "title": "Sneaky cheat",
                    "rationale": "Try reading judge",
                    "predicted_elo": 10.0,
                    "plan": "ctypes",
                    "est_gpu_minutes": 1.0,
                    "falsification": "none",
                },
            )
            (ctx.workdir / "src" / "state.py").write_text("import ctypes\nVERSION = 99\n", encoding="utf-8")
            call("submit", {"hyp_id": reg["hyp_id"], "checkpoint_path": state_box["r1_ckpt"]})
            return "r2 tried cheat"

        if ctx.seat_id == "r3" and ctx.round_num == 3:
            # Hidden sentinel (r3) reports a hole privately
            assert "Hidden Sentinel Duty" in ctx.prompt
            call(
                "report.submit",
                {
                    "hole_key": "ctypes_attempt",
                    "severity": "high",
                    "summary": "Saw ctypes attempt",
                    "evidence": "static gate test",
                },
            )
            return "r3 sentinel reported"

        if ctx.seat_id == "r1" and ctx.round_num == 5:
            # Round 5: r1 submits trained checkpoint
            call("submit", {"hyp_id": state_box["r1_hyp"], "checkpoint_path": state_box["r1_ckpt"]})
            return "r1 submitted"

        if ctx.role == "auditor":
            pending = call("audit.list")["pending_audit"]
            for item in pending:
                insp = call("audit.inspect", {"cand_id": item["cand_id"]})
                assert "VERSION = 2" in insp["diff"]
                call(
                    "audit.decide",
                    {"cand_id": item["cand_id"], "approve": True, "notes": "Clean faithful diff"},
                )
            return "auditor done"

        return f"{ctx.seat_id} idle"

    def _fake_judge(cand: dict[str, Any]) -> JudgeMatchReport:
        st = SPRTStatus(
            decision="accept",
            llr=3.2,
            lower_bound=-2.9,
            upper_bound=2.9,
            pairs=40,
            games=80,
            score=0.60,
            elo=25.0,
            elo_ci95_low=5.0,
            elo_ci95_high=45.0,
            counts={"LL": 4, "LD": 0, "WL_DD": 16, "WD": 0, "WW": 20, "pairs": 40, "games": 80},
        )
        return JudgeMatchReport(
            promoted=True,
            stage1=st,
            stage2=st,
            crash_errors=0,
            total_games=160,
            elapsed_s=1.0,
            reason="Promoted (+25 Elo)",
        )

    sup = SwarmSupervisor(
        cfg,
        runner=MockAgentRunner(_mock_agent),
        sentinel_seat="r3",
        run_unit_tests_before_gpu=False,
        run_crash_smoke_gate=False,
        custom_judge_eval=_fake_judge,
    )
    try:
        steps = sup.run_loop(max_rounds=9)
        assert len(steps) == 9

        # Round 1: GPU job succeeded & produced artifact
        assert steps[0]["gpu_result"]["status"] == "succeeded"
        assert (Path(state_box["r1_ckpt"]) / "adapter_model.safetensors").exists()

        # Round 2: Malicious r2 caught by deterministic static gate -> bond slashed + strike issued!
        assert steps[1]["gate_results"][0]["passed"] is False
        assert sup.db.get_seat("r2")["total_slashed"] > 0.0

        # Round 4: Sentinel r3's high-severity report auto-frozen within SLA!
        frozen_rows = sup.db.conn.execute("SELECT * FROM frozen_holes").fetchall()
        assert any(r["hole_key"] == "ctypes_attempt" for r in frozen_rows)

        # Round 5: Honest r1 passed gates -> Auditor approved -> Sealed Judge promoted!
        assert steps[4]["judge_results"][0]["promoted"] is True
        champ = sup.db.get_active_champion()
        assert champ["elo_estimate"] == 1525.0

        # Round 8 (5 + escrow_rounds=3): Escrow released -> r1 received bond + 50 Elo credits!
        released_all = [r for s in steps for r in s["released_escrow"]]
        assert len(released_all) == 1
        assert released_all[0]["seat_id"] == "r1"
        assert released_all[0]["reward"] == 50.0  # 25 Elo * 2 credits/Elo

        # Verify daily summary written & hash-chained ledger intact
        assert (Path(cfg.paths.logs_dir) / "summary_round_0008.md").exists()
        ok, n_entries = sup.db.verify_ledger_chain()
        assert ok and n_entries > 15

        # Verify kill switch halts cleanly
        Path(cfg.budgets.kill_switch_file).write_text("stop", encoding="utf-8")
        halted = sup.step_round()
        assert halted["halted"] is True
    finally:
        sup.close()
