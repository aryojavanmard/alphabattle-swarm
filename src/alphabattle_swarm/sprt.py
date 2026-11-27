"""Fishtest Pentanomial SPRT (Sequential Probability Ratio Test) and Two-Stage Promotion Ratchet.

Every evaluation pair runs 2 games on the EXACT same Showdown battle seed with sides swapped
(Candidate=p1 vs Champion=p2, then Champion=p1 vs Candidate=p2). This removes random-team draw
variance in gen9randombattle and groups outcomes into 5 pentanomial buckets:
  - LL (score 0.00): candidate lost both games
  - LD (score 0.25): 1 loss + 1 draw
  - WL/DD (score 0.50): 1 win + 1 loss (or 2 draws)
  - WD (score 0.75): 1 win + 1 draw
  - WW (score 1.00): candidate won both games
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from alphabattle_swarm.config import SPRTConfig

PAIR_SCORES = (0.0, 0.25, 0.5, 0.75, 1.0)
SPRTDecision = Literal["accept", "reject", "continue", "inconclusive"]


def elo_to_score(elo: float) -> float:
    """Standard logistic expected score for an Elo difference."""
    return 1.0 / (1.0 + 10.0 ** (-elo / 400.0))


def score_to_elo(score: float) -> float:
    """Inverse logistic Elo difference, safely clamped near 0 and 1."""
    s = min(max(score, 1e-6), 1.0 - 1e-6)
    return -400.0 * math.log10((1.0 / s) - 1.0)


@dataclass
class PentanomialCounts:
    """Counts of paired mirrored-seed game outcomes from Candidate's perspective."""

    ll: int = 0
    ld: int = 0
    wl_dd: int = 0
    wd: int = 0
    ww: int = 0

    def add_pair(self, score_game1: float, score_game2: float) -> None:
        """Record one mirrored pair where each game score is in {0.0, 0.5, 1.0}."""
        total = round((score_game1 + score_game2) * 2)  # integer in 0..4
        if total == 0:
            self.ll += 1
        elif total == 1:
            self.ld += 1
        elif total == 2:
            self.wl_dd += 1
        elif total == 3:
            self.wd += 1
        elif total == 4:
            self.ww += 1
        else:
            raise ValueError(f"Invalid pair scores: ({score_game1}, {score_game2})")

    @property
    def total_pairs(self) -> int:
        return self.ll + self.ld + self.wl_dd + self.wd + self.ww

    @property
    def total_games(self) -> int:
        return 2 * self.total_pairs

    def as_tuple(self) -> tuple[int, int, int, int, int]:
        return (self.ll, self.ld, self.wl_dd, self.wd, self.ww)

    def to_dict(self) -> dict[str, int]:
        return {
            "LL": self.ll,
            "LD": self.ld,
            "WL_DD": self.wl_dd,
            "WD": self.wd,
            "WW": self.ww,
            "pairs": self.total_pairs,
            "games": self.total_games,
        }


@dataclass(frozen=True)
class SPRTStatus:
    decision: SPRTDecision
    llr: float
    lower_bound: float
    upper_bound: float
    pairs: int
    games: int
    score: float
    elo: float
    elo_ci95_low: float
    elo_ci95_high: float
    counts: dict[str, int]


def pentanomial_llr(
    counts: PentanomialCounts,
    *,
    elo0: float = 0.0,
    elo1: float = 15.0,
    regularization: float = 0.5,
) -> float:
    """Fishtest generalized pentanomial log-likelihood ratio (profiled variance).

    LLR = (N / 2) * ln((sigma^2 + (mu - mu0)^2) / (sigma^2 + (mu - mu1)^2))
    Regularizing empty buckets by +0.5 prevents degenerate zero-variance spikes in the first few pairs.
    """
    n = counts.total_pairs
    if n == 0:
        return 0.0

    raw = counts.as_tuple()
    reg_total = float(n) + 5.0 * regularization
    probs = [(c + regularization) / reg_total for c in raw]
    mu = sum(p * s for p, s in zip(probs, PAIR_SCORES))
    var = sum(p * ((s - mu) ** 2) for p, s in zip(probs, PAIR_SCORES))
    var = max(var, 1e-6)

    mu0 = elo_to_score(elo0)
    mu1 = elo_to_score(elo1)
    num = var + (mu - mu0) ** 2
    den = var + (mu - mu1) ** 2
    return 0.5 * float(n) * math.log(num / den)


def evaluate_sprt(
    counts: PentanomialCounts,
    *,
    elo0: float,
    elo1: float,
    alpha: float,
    beta: float,
    max_pairs: int,
) -> SPRTStatus:
    """Evaluate pentanomial SPRT bounds and Elo 95% CI."""
    if not (0.0 < alpha < 0.5 and 0.0 < beta < 0.5):
        raise ValueError(f"alpha and beta must be in (0, 0.5), got ({alpha}, {beta})")
    if elo1 <= elo0:
        raise ValueError(f"elo1 ({elo1}) must exceed elo0 ({elo0})")

    upper = math.log((1.0 - beta) / alpha)
    lower = math.log(beta / (1.0 - alpha))
    n = counts.total_pairs
    llr = pentanomial_llr(counts, elo0=elo0, elo1=elo1)

    if n == 0:
        return SPRTStatus(
            decision="continue",
            llr=0.0,
            lower_bound=lower,
            upper_bound=upper,
            pairs=0,
            games=0,
            score=0.5,
            elo=0.0,
            elo_ci95_low=-400.0,
            elo_ci95_high=400.0,
            counts=counts.to_dict(),
        )

    raw = counts.as_tuple()
    emp_probs = [c / float(n) for c in raw]
    mu = sum(p * s for p, s in zip(emp_probs, PAIR_SCORES))
    var = sum(p * ((s - mu) ** 2) for p, s in zip(emp_probs, PAIR_SCORES))
    se = math.sqrt(max(var, 1e-6) / float(n))
    ci_lo = score_to_elo(max(1e-4, mu - 1.96 * se))
    ci_hi = score_to_elo(min(1.0 - 1e-4, mu + 1.96 * se))
    elo = score_to_elo(mu)

    if llr >= upper:
        decision: SPRTDecision = "accept"
    elif llr <= lower:
        decision = "reject"
    elif n >= max_pairs:
        decision = "inconclusive"
    else:
        decision = "continue"

    return SPRTStatus(
        decision=decision,
        llr=round(llr, 4),
        lower_bound=round(lower, 4),
        upper_bound=round(upper, 4),
        pairs=n,
        games=counts.total_games,
        score=round(mu, 4),
        elo=round(elo, 2),
        elo_ci95_low=round(ci_lo, 2),
        elo_ci95_high=round(ci_hi, 2),
        counts=counts.to_dict(),
    )


def stage_params(cfg: SPRTConfig, stage: Literal[1, 2]) -> dict[str, float | int]:
    if stage == 1:
        return {
            "elo0": cfg.stage1_elo0,
            "elo1": cfg.stage1_elo1,
            "alpha": cfg.stage1_alpha,
            "beta": cfg.stage1_beta,
            "max_pairs": cfg.stage1_max_pairs,
        }
    return {
        "elo0": cfg.stage2_elo0,
        "elo1": cfg.stage2_elo1,
        "alpha": cfg.stage2_alpha,
        "beta": cfg.stage2_beta,
        "max_pairs": cfg.stage2_max_pairs,
    }
