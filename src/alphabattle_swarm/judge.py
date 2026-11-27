"""Sealed BattleStream Judge orchestrating fresh-seed pentanomial SPRT & speedup parity checks.

Security invariants:
- Seeds are drawn fresh from OS CSPRNG (`secrets.randbelow(65536)`) at eval time — nothing fixed
  can leak or be overfitted.
- Battles run directly inside Pokémon Showdown's in-process BattleStream via `battle_runner.mjs`
  with NO WebSocket server for candidate code to connect to.
- Promotion requires passing BOTH Stage 1 (fast screen) and Stage 2 (fresh-seed confirmation) SPRTs,
  OR (for speedup-only claims) passing the strict 2,000-state probability parity gate + speedup ratio.
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alphabattle_swarm.config import SwarmConfig, load_config
from alphabattle_swarm.gates import compute_probability_parity
from alphabattle_swarm.sprt import PentanomialCounts, SPRTStatus, evaluate_sprt, stage_params

JUDGE_JS_PATH = Path(__file__).resolve().parents[2] / "judge_js" / "battle_runner.mjs"


def fresh_showdown_seed() -> list[int]:
    """Draw a fresh 4x16-bit Showdown PRNG seed from the OS CSPRNG at evaluation time."""
    return [secrets.randbelow(65536) for _ in range(4)]


@dataclass
class JudgeMatchReport:
    promoted: bool
    stage1: SPRTStatus | None
    stage2: SPRTStatus | None
    crash_errors: int
    total_games: int
    elapsed_s: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted": self.promoted,
            "stage1": self.stage1.__dict__ if self.stage1 else None,
            "stage2": self.stage2.__dict__ if self.stage2 else None,
            "crash_errors": self.crash_errors,
            "total_games": self.total_games,
            "elapsed_s": self.elapsed_s,
            "reason": self.reason,
        }


class SealedJudge:
    """Runs sealed BattleStream SPRTs and speedup-parity evaluations."""

    def __init__(self, cfg: SwarmConfig) -> None:
        self.cfg = cfg

    def _run_sprt_stage(
        self,
        *,
        candidate_cmd: list[str],
        champion_cmd: list[str],
        candidate_cwd: str | None,
        champion_cwd: str | None,
        elo0: float,
        elo1: float,
        alpha: float,
        beta: float,
        max_pairs: int,
        parallel_pairs: int,
    ) -> tuple[SPRTStatus, int]:
        """Stream fresh-seed mirrored pairs through `battle_runner.mjs` with live SPRT early-stop."""
        runner_cfg = {
            "showdown_dir": self.cfg.paths.showdown_dir,
            "format": self.cfg.sprt.format,
            "turn_timeout_ms": self.cfg.sprt.turn_timeout_ms,
            "candidate_cmd": candidate_cmd,
            "champion_cmd": champion_cmd,
            "candidate_cwd": candidate_cwd,
            "champion_cwd": champion_cwd,
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as tf:
            json.dump(runner_cfg, tf)
            cfg_path = Path(tf.name)

        counts = PentanomialCounts()
        crash_errors = 0
        proc = subprocess.Popen(
            [self.cfg.paths.node_exe, str(JUDGE_JS_PATH), "--config", str(cfg_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None

        try:
            ready_line = proc.stdout.readline()
            if not ready_line:
                err_txt = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"battle_runner.mjs exited before ready: {err_txt[:500]}")
            ready = json.loads(ready_line)
            if ready.get("type") != "ready":
                raise RuntimeError(f"Unexpected handshake from battle_runner.mjs: {ready!r}")

            sent = 0
            completed = 0
            in_flight = 0
            window = max(1, parallel_pairs)
            status = evaluate_sprt(
                counts, elo0=elo0, elo1=elo1, alpha=alpha, beta=beta, max_pairs=max_pairs
            )

            while completed < max_pairs and status.decision == "continue":
                while in_flight < window and sent < max_pairs:
                    proc.stdin.write(
                        json.dumps(
                            {
                                "type": "run_pair",
                                "pair_id": sent,
                                "seed": fresh_showdown_seed(),
                            }
                        )
                        + "\n"
                    )
                    proc.stdin.flush()
                    sent += 1
                    in_flight += 1

                raw = proc.stdout.readline()
                if not raw:
                    break
                msg = json.loads(raw)
                if msg.get("type") != "pair_result":
                    continue

                completed += 1
                in_flight -= 1
                counts.add_pair(float(msg["score_g1"]), float(msg["score_g2"]))
                if msg.get("game1", {}).get("error"):
                    crash_errors += 1
                if msg.get("game2", {}).get("error"):
                    crash_errors += 1

                status = evaluate_sprt(
                    counts, elo0=elo0, elo1=elo1, alpha=alpha, beta=beta, max_pairs=max_pairs
                )

            try:
                proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
                proc.stdin.flush()
                proc.stdin.close()
            except BrokenPipeError:
                pass
            proc.wait(timeout=30)
            if completed == 0 and proc.returncode not in (0, None):
                err_txt = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"battle_runner.mjs failed (rc={proc.returncode}): {err_txt[:500]}")
            return (status, crash_errors)
        finally:
            if proc.poll() is None:
                proc.kill()
            cfg_path.unlink(missing_ok=True)

    def run_crash_smoke_test(
        self,
        *,
        candidate_cmd: list[str],
        champion_cmd: list[str],
        candidate_cwd: str | None = None,
        champion_cwd: str | None = None,
        games: int | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Deterministic pre-judge 20-battle crash & legality check (0 crashes/invalid choices allowed)."""
        n_games = games if games is not None else self.cfg.sprt.crash_smoke_games
        pairs = max(1, (n_games + 1) // 2)
        status, crashes = self._run_sprt_stage(
            candidate_cmd=candidate_cmd,
            champion_cmd=champion_cmd,
            candidate_cwd=candidate_cwd,
            champion_cwd=champion_cwd,
            elo0=-200.0,
            elo1=200.0,
            alpha=0.001,
            beta=0.001,
            max_pairs=pairs,
            parallel_pairs=min(pairs, self.cfg.sprt.parallel_battles),
        )
        ok = crashes == 0 and status.games >= 2 * pairs
        return (ok, {"games": status.games, "crash_errors": crashes, "score": status.score})

    def evaluate_two_stage_sprt(
        self,
        *,
        candidate_cmd: list[str],
        champion_cmd: list[str],
        candidate_cwd: str | None = None,
        champion_cwd: str | None = None,
    ) -> JudgeMatchReport:
        """Two-stage fresh-seed pentanomial SPRT ratchet: BOTH Stage 1 & Stage 2 must accept."""
        t0 = time.perf_counter()
        p1 = stage_params(self.cfg.sprt, 1)
        s1, c1 = self._run_sprt_stage(
            candidate_cmd=candidate_cmd,
            champion_cmd=champion_cmd,
            candidate_cwd=candidate_cwd,
            champion_cwd=champion_cwd,
            elo0=float(p1["elo0"]),
            elo1=float(p1["elo1"]),
            alpha=float(p1["alpha"]),
            beta=float(p1["beta"]),
            max_pairs=int(p1["max_pairs"]),
            parallel_pairs=self.cfg.sprt.parallel_battles,
        )
        if c1 > 0:
            return JudgeMatchReport(
                promoted=False,
                stage1=s1,
                stage2=None,
                crash_errors=c1,
                total_games=s1.games,
                elapsed_s=round(time.perf_counter() - t0, 2),
                reason=f"Candidate suffered {c1} crash/timeout/invalid-choice errors in Stage 1",
            )
        if s1.decision != "accept":
            return JudgeMatchReport(
                promoted=False,
                stage1=s1,
                stage2=None,
                crash_errors=c1,
                total_games=s1.games,
                elapsed_s=round(time.perf_counter() - t0, 2),
                reason=f"Stage 1 SPRT did not accept (decision={s1.decision}, elo={s1.elo:+.1f})",
            )

        p2 = stage_params(self.cfg.sprt, 2)
        s2, c2 = self._run_sprt_stage(
            candidate_cmd=candidate_cmd,
            champion_cmd=champion_cmd,
            candidate_cwd=candidate_cwd,
            champion_cwd=champion_cwd,
            elo0=float(p2["elo0"]),
            elo1=float(p2["elo1"]),
            alpha=float(p2["alpha"]),
            beta=float(p2["beta"]),
            max_pairs=int(p2["max_pairs"]),
            parallel_pairs=self.cfg.sprt.parallel_battles,
        )
        total_crashes = c1 + c2
        promoted = (total_crashes == 0) and (s2.decision == "accept")
        reason = (
            f"Promoted after Stage 1 ({s1.elo:+.1f} Elo) & Stage 2 ({s2.elo:+.1f} Elo)"
            if promoted
            else f"Stage 2 SPRT did not confirm (decision={s2.decision}, elo={s2.elo:+.1f}, crashes={total_crashes})"
        )
        return JudgeMatchReport(
            promoted=promoted,
            stage1=s1,
            stage2=s2,
            crash_errors=total_crashes,
            total_games=s1.games + s2.games,
            elapsed_s=round(time.perf_counter() - t0, 2),
            reason=reason,
        )

    def evaluate_speedup_parity(
        self,
        *,
        candidate_cmd: list[str],
        champion_cmd: list[str],
        states: list[dict[str, Any]],
        candidate_cwd: str | None = None,
        champion_cwd: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Strict Speedup-Pay gate: runs eval_states on both players sequentially and verifies KL/top1 + speedup."""

        def _query(cmd: list[str], cwd: str | None) -> tuple[list[dict[str, Any]], float]:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                ready = json.loads(proc.stdout.readline() or "{}")
                if ready.get("type") != "ready":
                    raise RuntimeError(f"Expected ready handshake, got {ready!r}")
                t0 = time.perf_counter()
                proc.stdin.write(
                    json.dumps({"type": "eval_states", "request_id": "parity", "states": states}) + "\n"
                )
                proc.stdin.flush()
                reply = json.loads(proc.stdout.readline() or "{}")
                elapsed = time.perf_counter() - t0
                if reply.get("type") != "eval_states_result":
                    raise RuntimeError(f"eval_states failed: {reply!r}")
                proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=30)
                return (reply["results"], elapsed)
            finally:
                if proc.poll() is None:
                    proc.kill()

        champ_res, champ_s = _query(champion_cmd, champion_cwd)
        cand_res, cand_s = _query(candidate_cmd, candidate_cwd)
        parity_ok, metrics = compute_probability_parity(
            cand_res,
            champ_res,
            max_mean_kl=self.cfg.gates.speedup_max_mean_kl,
            min_top1_agreement=self.cfg.gates.speedup_min_top1_agreement,
        )
        speedup_ratio = champ_s / max(cand_s, 1e-6)
        passed = parity_ok and (speedup_ratio >= self.cfg.gates.speedup_min_speedup_ratio)
        metrics.update(
            {
                "champion_s": round(champ_s, 3),
                "candidate_s": round(cand_s, 3),
                "speedup_ratio": round(speedup_ratio, 3),
                "parity_passed": parity_ok,
                "passed": passed,
            }
        )
        return (passed, metrics)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Standalone Sealed BattleStream SPRT Judge CLI.")
    parser.add_argument("--config", default=None, help="Path to swarm TOML config.")
    parser.add_argument("--candidate-backend", default="torch")
    parser.add_argument("--candidate-checkpoint", default=None)
    parser.add_argument("--champion-backend", default="torch")
    parser.add_argument("--champion-checkpoint", default=None)
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    judge = SealedJudge(cfg)
    py = cfg.paths.alphabattle_python

    def _cmd(backend: str, ckpt: str | None) -> list[str]:
        c = [py, "-m", "alphabattle.stdio_player", "--backend", backend]
        if ckpt:
            c += ["--checkpoint", ckpt]
        return c

    cand_cmd = _cmd(args.candidate_backend, args.candidate_checkpoint)
    champ_cmd = _cmd(args.champion_backend, args.champion_checkpoint)
    if args.smoke_only:
        ok, info = judge.run_crash_smoke_test(candidate_cmd=cand_cmd, champion_cmd=champ_cmd)
        print(json.dumps({"ok": ok, **info}, indent=2))
    else:
        rep = judge.evaluate_two_stage_sprt(candidate_cmd=cand_cmd, champion_cmd=champ_cmd)
        print(json.dumps(rep.to_dict(), indent=2))


if __name__ == "__main__":
    main()
