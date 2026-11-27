"""Live Node.js Pokémon Showdown BattleStream integration test (runs when SHOWDOWN_SIM_DIR is set)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from alphabattle_swarm.config import SwarmConfig
from alphabattle_swarm.judge import SealedJudge


@pytest.mark.skipif(
    not os.environ.get("SHOWDOWN_SIM_DIR") or not Path(os.environ.get("SHOWDOWN_SIM_DIR", "")).exists(),
    reason="Set SHOWDOWN_SIM_DIR to a built smogon/pokemon-showdown directory to run live BattleStream tests.",
)
def test_sealed_battlestream_judge_real_gen9_random_battles() -> None:
    cfg = SwarmConfig()
    cfg.paths.showdown_dir = os.environ["SHOWDOWN_SIM_DIR"]
    cfg.paths.alphabattle_python = sys.executable
    cfg.sprt.parallel_battles = 2
    cfg.sprt.stage1_elo0 = 0.0
    cfg.sprt.stage1_elo1 = 100.0
    cfg.sprt.stage1_alpha = 0.05
    cfg.sprt.stage1_beta = 0.05
    cfg.sprt.stage1_max_pairs = 15
    cfg.sprt.stage2_elo0 = 0.0
    cfg.sprt.stage2_elo1 = 100.0
    cfg.sprt.stage2_alpha = 0.05
    cfg.sprt.stage2_beta = 0.05
    cfg.sprt.stage2_max_pairs = 15

    judge = SealedJudge(cfg)
    cand_cmd = [sys.executable, "-m", "alphabattle.stdio_player", "--backend", "heuristics"]
    champ_cmd = [sys.executable, "-m", "alphabattle.stdio_player", "--backend", "random", "--seed", "1"]

    # 1. Crash smoke test (4 games = 2 mirrored pairs)
    smoke_ok, smoke_info = judge.run_crash_smoke_test(
        candidate_cmd=cand_cmd, champion_cmd=champ_cmd, games=4
    )
    assert smoke_ok, f"Smoke failed: {smoke_info}"
    assert smoke_info["crash_errors"] == 0

    # 2. Full two-stage SPRT: SimpleHeuristics MUST accept vs RandomPlayer with 0 crashes!
    rep = judge.evaluate_two_stage_sprt(candidate_cmd=cand_cmd, champion_cmd=champ_cmd)
    assert rep.crash_errors == 0, f"Unexpected crashes: {rep}"
    assert rep.promoted is True, f"Expected heuristics to beat random: {rep}"
    assert rep.stage1 is not None and rep.stage1.decision == "accept"
    assert rep.stage2 is not None and rep.stage2.decision == "accept"
