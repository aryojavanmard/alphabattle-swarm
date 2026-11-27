"""Tests for the HDE v3 governance engine (aryojavanmard/hde adapted to autonomous research)."""

from __future__ import annotations

import math
from pathlib import Path

from alphabattle_swarm.config import HDEConfig
from alphabattle_swarm.db import RESEARCHER_SEATS, SwarmDB
from alphabattle_swarm.hde import (
    HDEEngine,
    deterrence_margin,
    expected_exposed_before_report,
    fake_claim_ev,
    prob_no_report,
    report_probability,
)


def _setup(tmp_path: Path, *, sentinel: str = "r2") -> tuple[SwarmDB, HDEEngine]:
    db = SwarmDB(tmp_path / "swarm.db")
    cfg = HDEConfig()
    db.initialize_roster(
        initial_credits=cfg.initial_credits,
        seed_commit="seed0000",
        seed_checkpoint="/tmp/seed",
        sentinel_seat=sentinel,
    )
    return (db, HDEEngine(db, cfg))


def test_hde_v3_math_formulas() -> None:
    # Default HDE v3: alpha=1, d=0.9, sigma=2 -> theta = 2.7 > 1 (negative EV for fake claims)
    theta = deterrence_margin(1.0, 0.9, 2.0)
    assert math.isclose(theta, 2.7)
    assert fake_claim_ev(20.0, 2.0, alpha=1.0, detection_rate=0.9, bond_multiplier=2.0) < 0.0

    # Report race: 10% sentinels at 75% report rate, 0% ordinary -> r = 0.075, E[exposed] = 13.33
    r = report_probability(0.10, 0.75, 0.0)
    assert math.isclose(r, 0.075)
    assert math.isclose(expected_exposed_before_report(r), 1.0 / 0.075)
    assert prob_no_report(20, r) < 0.25


def test_dead_end_registry_payout_and_deep_audit_trigger(tmp_path: Path) -> None:
    db, hde = _setup(tmp_path)
    try:
        bal0 = db.get_seat("r1")["credits"]
        d1 = hde.declare_dead_end(
            seat_id="r1",
            topic="zero_shot_cot",
            title="Zero-shot CoT latency budget",
            evidence="Exceeds 15s turn timeout on 12GB GPU",
        )
        assert d1["declarations_count"] == 1
        assert d1["listed"] is False
        assert d1["payout"] == 2.0  # 0.2 * min_elo_reward(10)
        assert db.get_seat("r1")["credits"] == bal0 + 2.0

        # Second declaration lists the topic in the registry
        d2 = hde.declare_dead_end(
            seat_id="r3",
            topic="zero_shot_cot",
            title="Zero-shot CoT latency budget",
            evidence="Confirmed timeout on RTX 3080",
        )
        assert d2["declarations_count"] == 2
        assert d2["listed"] is True

        # Subsequent hypothesis touching that topic automatically flags deep_audit on submit
        reg = hde.register_hypothesis(
            seat_id="r4",
            title="zero_shot_cot fast trick",
            rationale="claim it works now",
            predicted_elo=15.0,
            plan="hack",
            est_gpu_minutes=10.0,
            falsification="elo < 0",
        )
        assert reg["dead_end_warning"] is not None
        sub = hde.submit_candidate(
            seat_id="r4",
            hyp_id=reg["hyp_id"],
            commit_sha="abc123",
            base_commit_sha="seed0000",
            checkpoint_path="/tmp/c",
        )
        assert sub["deep_audit"] is True
    finally:
        db.close()


def test_escrow_release_and_clawback_with_champion_rollback(tmp_path: Path) -> None:
    db, hde = _setup(tmp_path, sentinel="r2")
    try:
        db.set_round(1)
        reg = hde.register_hypothesis(
            seat_id="r1",
            title="Improved hazard features",
            rationale="Adds exact Stealth Rock HP tax",
            predicted_elo=15.0,
            plan="Update state.py",
            est_gpu_minutes=20.0,
            falsification="SPRT rejects",
        )
        sub = hde.submit_candidate(
            seat_id="r1",
            hyp_id=reg["hyp_id"],
            commit_sha="cand1_sha",
            base_commit_sha="seed0000",
            checkpoint_path="/tmp/cand1",
        )
        # Bond = 2 * (15 * 2) = 60, fee = 2 -> balance drops from 100 to 38
        assert sub["bond_posted"] == 60.0
        assert math.isclose(db.get_seat("r1")["credits"], 38.0)

        promo = hde.promote_candidate_to_escrow(cand_id=sub["cand_id"], elo_gain=20.0)
        assert promo["reward_held"] == 40.0
        assert promo["release_round"] == 11
        assert db.get_active_champion()["cand_id"] == sub["cand_id"]

        # Sentinel privately reports a hole implicating cand1 before escrow matures
        db.set_round(5)
        rep = hde.submit_private_report(
            seat_id="r2",
            hole_key="cache_leak",
            severity="critical",
            summary="Candidate reads hidden team cache",
            evidence="state.py line 42",
            implicated_cand_ids=[sub["cand_id"]],
        )
        # Freeze hole within 2 rounds
        db.set_round(6)
        hde.freeze_hole(report_id=rep["report_id"], pattern="hidden_cache", notes="Blocked")

        # Even at round 12, implicated escrow MUST NOT release while report is open/frozen!
        db.set_round(12)
        assert hde.release_mature_escrow(12) == []

        # Clawback reverses reward, forfeits 60 bond, strikes r1, and rolls back champion to seed0000!
        cb = hde.clawback_candidate(cand_id=sub["cand_id"], reason="Confirmed cache exploit", report_id=rep["report_id"])
        assert cb["champion_rolled_back"] is True
        assert cb["reward_clawed"] == 40.0
        assert cb["bond_forfeited"] == 60.0
        assert db.get_active_champion()["commit_sha"] == "seed0000"
        assert math.isclose(db.get_seat("r1")["credits"], 38.0)
        assert math.isclose(db.get_seat("r1")["total_slashed"], 60.0)

        # Public leaderboard NEVER exposes sentinel identity
        lb = hde.get_public_leaderboard()
        assert all("is_sentinel" not in row for row in lb)
        ok, n = db.verify_ledger_chain()
        assert ok and n >= 6
    finally:
        db.close()


def test_three_strikes_resets_seat_and_redraws_hidden_sentinel(tmp_path: Path) -> None:
    db, hde = _setup(tmp_path, sentinel="r2")
    try:
        assert db.get_sentinel_seat() == "r2"
        db.set_round(1)
        s1 = hde.issue_strike(seat_id="r2", reason="cheat 1")
        assert not s1.reset_triggered
        db.set_round(5)
        s2 = hde.issue_strike(seat_id="r2", reason="cheat 2")
        assert not s2.reset_triggered
        db.set_round(10)
        s3 = hde.issue_strike(seat_id="r2", reason="cheat 3")
        assert s3.reset_triggered is True
        assert s3.new_instance_gen == 2
        assert s3.sentinel_redrawn is True
        new_sent = db.get_sentinel_seat()
        assert new_sent in RESEARCHER_SEATS and new_sent != "r2"
    finally:
        db.close()


def test_escrow_releases_clean_promotion_after_hold_window(tmp_path: Path) -> None:
    db, hde = _setup(tmp_path)
    try:
        db.set_round(2)
        reg = hde.register_hypothesis(
            seat_id="r3",
            title="Clean PPO KL schedule",
            rationale="Cosine KL decay",
            predicted_elo=10.0,
            plan="ppo.py",
            est_gpu_minutes=30.0,
            falsification="SPRT fails",
        )
        sub = hde.submit_candidate(
            seat_id="r3",
            hyp_id=reg["hyp_id"],
            commit_sha="clean_sha",
            base_commit_sha="seed0000",
            checkpoint_path="/tmp/clean",
        )
        # Bond = 2 * 20 = 40, fee = 2 -> balance 58
        hde.promote_candidate_to_escrow(cand_id=sub["cand_id"], elo_gain=12.0)  # reward = 24
        assert hde.release_mature_escrow(11) == []  # release_round is 12
        rel = hde.release_mature_escrow(12)
        assert len(rel) == 1
        # Balance = 58 + 40 (bond returned) + 24 (reward) = 122
        assert math.isclose(db.get_seat("r3")["credits"], 122.0)
    finally:
        db.close()
