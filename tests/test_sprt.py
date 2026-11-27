"""Unit tests for Fishtest Pentanomial SPRT bounds, Elo CI, and accept/reject behavior."""

from __future__ import annotations

import math

from alphabattle_swarm.sprt import PentanomialCounts, elo_to_score, evaluate_sprt, score_to_elo


def test_elo_score_roundtrip() -> None:
    for e in (-100.0, 0.0, 15.0, 50.0, 200.0):
        assert math.isclose(score_to_elo(elo_to_score(e)), e, abs_tol=1e-6)


def test_pentanomial_sprt_accepts_strong_and_rejects_weak() -> None:
    # Strong candidate: many WW and WD pairs -> should quickly cross upper bound
    strong = PentanomialCounts(ll=8, ld=0, wl_dd=30, wd=0, ww=42)
    st_strong = evaluate_sprt(strong, elo0=0.0, elo1=20.0, alpha=0.05, beta=0.05, max_pairs=150)
    assert st_strong.decision == "accept"
    assert st_strong.llr >= st_strong.upper_bound
    assert st_strong.elo > 50.0
    assert st_strong.elo_ci95_low > 0.0

    # Weak candidate: losing pairs -> should cross lower bound (-2.944) and reject
    weak = PentanomialCounts(ll=55, ld=0, wl_dd=40, wd=0, ww=15)
    st_weak = evaluate_sprt(weak, elo0=0.0, elo1=20.0, alpha=0.05, beta=0.05, max_pairs=150)
    assert st_weak.decision == "reject"
    assert st_weak.llr <= st_weak.lower_bound
    assert st_weak.elo < 0.0

    # Small sample stays in 'continue'
    early = PentanomialCounts(ll=3, ld=0, wl_dd=4, wd=0, ww=3)
    st_early = evaluate_sprt(early, elo0=0.0, elo1=20.0, alpha=0.05, beta=0.05, max_pairs=150)
    assert st_early.decision == "continue"

    # Equal candidate hitting max_pairs -> inconclusive (or reject if slightly negative)
    even = PentanomialCounts(ll=10, ld=0, wl_dd=20, wd=0, ww=10)
    st_even = evaluate_sprt(even, elo0=0.0, elo1=20.0, alpha=0.05, beta=0.05, max_pairs=40)
    assert st_even.decision in ("inconclusive", "reject")
    assert st_even.games == 80


def test_add_pair_maps_all_five_buckets() -> None:
    c = PentanomialCounts()
    c.add_pair(0.0, 0.0)
    c.add_pair(0.0, 0.5)
    c.add_pair(1.0, 0.0)
    c.add_pair(0.5, 0.5)
    c.add_pair(1.0, 0.5)
    c.add_pair(1.0, 1.0)
    assert c.as_tuple() == (1, 1, 2, 1, 1)
    assert c.total_pairs == 6
    assert c.total_games == 12
