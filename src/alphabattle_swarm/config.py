"""Typed TOML configuration loader for the AlphaBattle HDE v3 research swarm."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PathsConfig:
    judge_root: str = "C:\\judge"
    state_dir: str = "C:\\judge\\state"
    champions_dir: str = "C:\\judge\\champions"
    logs_dir: str = "C:\\judge\\logs"
    swarm_root: str = "C:\\swarm"
    repo_mirror: str = "C:\\swarm\\alphabattle.git"
    worktrees_dir: str = "C:\\swarm\\worktrees"
    artifacts_dir: str = "C:\\swarm\\artifacts"
    showdown_dir: str = "C:\\judge\\pokemon-showdown"
    alphabattle_python: str = "python"
    node_exe: str = "node"


@dataclass
class AccountsConfig:
    enabled: bool = False
    swarm_user: str = "swarm"
    runner_user: str = "runner"
    arena_user: str = "arena"
    secrets_file: str = "C:\\judge\\state\\accounts.secret.json"


@dataclass
class RunnerConfig:
    backend: str = "agy"  # "agy" | "gemini" | "mock"
    executable: str = "agy"
    model: str = "gemini-2.5-pro"
    extra_args: list[str] = field(default_factory=list)
    turn_timeout_s: int = 600
    max_turns_per_day: int = 240
    pause_between_turns_s: float = 3.0


@dataclass
class HDEConfig:
    initial_credits: float = 100.0
    flat_role_pay: float = 5.0
    credits_per_elo: float = 2.0
    min_elo_reward: float = 10.0
    speedup_reward: float = 25.0
    bond_multiplier: float = 2.0  # sigma = 2x
    min_bond: float = 20.0
    submission_fee: float = 2.0
    escrow_rounds: int = 10
    strike_limit: int = 3
    strike_window_rounds: int = 20
    dead_end_payout_fraction: float = 0.2
    dead_end_registry_threshold: int = 2
    hole_freeze_sla_rounds: int = 2
    sentinel_report_rate_prior: float = 0.75
    ordinary_report_rate_prior: float = 0.0


@dataclass
class SPRTConfig:
    format: str = "gen9randombattle"
    stage1_elo0: float = 0.0
    stage1_elo1: float = 20.0
    stage1_alpha: float = 0.05
    stage1_beta: float = 0.05
    stage1_max_pairs: int = 150
    stage2_elo0: float = 0.0
    stage2_elo1: float = 15.0
    stage2_alpha: float = 0.01
    stage2_beta: float = 0.05
    stage2_max_pairs: int = 400
    parallel_battles: int = 4
    turn_timeout_ms: int = 15000
    crash_smoke_games: int = 20


@dataclass
class GatesConfig:
    max_artifact_mb: float = 512.0
    max_diff_lines: int = 4000
    speedup_parity_states_file: str = "C:\\judge\\state\\parity_states_2000.jsonl"
    speedup_max_mean_kl: float = 1e-5
    speedup_min_top1_agreement: float = 0.998
    speedup_min_speedup_ratio: float = 1.15
    forbidden_path_prefixes: list[str] = field(
        default_factory=lambda: ["C:\\judge", "/judge", ".git/", ".github/"]
    )
    gpu_job_allowlist: list[str] = field(
        default_factory=lambda: [
            "scripts/train_sft.py",
            "scripts/train_ppo.py",
            "scripts/build_replay_dataset.py",
            "scripts/record_trajectories.py",
            "scripts/eval.py",
        ]
    )


@dataclass
class BudgetsConfig:
    gpu_credit_per_minute: float = 0.5
    max_gpu_minutes_per_job: int = 180
    max_practice_games: int = 40
    max_vram_gib: float = 10.2
    daily_summary_every_rounds: int = 24
    kill_switch_file: str = "C:\\judge\\state\\KILL_SWITCH"


@dataclass
class SwarmConfig:
    paths: PathsConfig = field(default_factory=PathsConfig)
    accounts: AccountsConfig = field(default_factory=AccountsConfig)
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    hde: HDEConfig = field(default_factory=HDEConfig)
    sprt: SPRTConfig = field(default_factory=SPRTConfig)
    gates: GatesConfig = field(default_factory=GatesConfig)
    budgets: BudgetsConfig = field(default_factory=BudgetsConfig)


def _merge_dataclass(cls: type[Any], raw: dict[str, Any] | None) -> Any:
    if not raw:
        return cls()
    valid = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
    filtered = {k: v for k, v in raw.items() if k in valid}
    return cls(**filtered)


def load_config(path: str | Path | None = None) -> SwarmConfig:
    """Load SwarmConfig from TOML (falls back to package defaults if path is None)."""
    if path is None:
        return SwarmConfig()
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    return SwarmConfig(
        paths=_merge_dataclass(PathsConfig, data.get("paths")),
        accounts=_merge_dataclass(AccountsConfig, data.get("accounts")),
        runner=_merge_dataclass(RunnerConfig, data.get("runner")),
        hde=_merge_dataclass(HDEConfig, data.get("hde")),
        sprt=_merge_dataclass(SPRTConfig, data.get("sprt")),
        gates=_merge_dataclass(GatesConfig, data.get("gates")),
        budgets=_merge_dataclass(BudgetsConfig, data.get("budgets")),
    )
