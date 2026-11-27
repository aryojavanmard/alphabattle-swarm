"""Swappable headless one-shot agent runners: Antigravity CLI (`agy -p`), Gemini CLI, or Mock.

Per AlphaBattle Research Swarm Design v1:
- Default runtime is `agy -p` (Antigravity CLI), since Gemini CLI stopped serving Google AI Pro
  and Ultra accounts on June 18, 2026.
- Swappable to `gemini -p` when running with a paid API key, or `mock` for deterministic CI tests.
- Every turn runs as a single one-shot process under the restricted `swarm` Windows account with
  a single-turn scoped bearer token (`SWARM_TURN_TOKEN`) in its environment.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from alphabattle_swarm.config import AccountsConfig, RunnerConfig
from alphabattle_swarm.sandbox import RunResult, run_sandboxed


@dataclass(frozen=True)
class TurnContext:
    seat_id: str
    role: str
    round_num: int
    prompt: str
    workdir: Path
    ipc_url: str
    turn_token: str


class AgentRunner(Protocol):
    def run_turn(self, ctx: TurnContext) -> RunResult: ...


class AgyCLIRunner:
    """Runs one-shot headless turns via Antigravity CLI (`agy -p <prompt>`)."""

    def __init__(self, runner_cfg: RunnerConfig, accounts_cfg: AccountsConfig) -> None:
        self.runner_cfg = runner_cfg
        self.accounts_cfg = accounts_cfg

    def run_turn(self, ctx: TurnContext) -> RunResult:
        cmd = [self.runner_cfg.executable, "-p", ctx.prompt, *self.runner_cfg.extra_args]
        env = {
            "SWARM_IPC_URL": ctx.ipc_url,
            "SWARM_TURN_TOKEN": ctx.turn_token,
            "SWARM_SEAT_ID": ctx.seat_id,
            "SWARM_ROUND": str(ctx.round_num),
        }
        return run_sandboxed(
            cmd,
            account_role="swarm",
            accounts_cfg=self.accounts_cfg,
            cwd=ctx.workdir,
            env=env,
            timeout_s=float(self.runner_cfg.turn_timeout_s),
        )


class GeminiCLIRunner:
    """Swappable headless runner for Gemini CLI (`gemini -p <prompt>`) with paid API key."""

    def __init__(self, runner_cfg: RunnerConfig, accounts_cfg: AccountsConfig) -> None:
        self.runner_cfg = runner_cfg
        self.accounts_cfg = accounts_cfg

    def run_turn(self, ctx: TurnContext) -> RunResult:
        cmd = [
            self.runner_cfg.executable or "gemini",
            "-m",
            self.runner_cfg.model,
            "-p",
            ctx.prompt,
            *self.runner_cfg.extra_args,
        ]
        env = {
            "SWARM_IPC_URL": ctx.ipc_url,
            "SWARM_TURN_TOKEN": ctx.turn_token,
            "SWARM_SEAT_ID": ctx.seat_id,
            "SWARM_ROUND": str(ctx.round_num),
        }
        return run_sandboxed(
            cmd,
            account_role="swarm",
            accounts_cfg=self.accounts_cfg,
            cwd=ctx.workdir,
            env=env,
            timeout_s=float(self.runner_cfg.turn_timeout_s),
        )


class MockAgentRunner:
    """Deterministic in-process callback runner for automated end-to-end tests."""

    def __init__(self, callback: Callable[[TurnContext], str]) -> None:
        self.callback = callback
        self.history: list[TurnContext] = []

    def run_turn(self, ctx: TurnContext) -> RunResult:
        self.history.append(ctx)
        out = self.callback(ctx)
        return RunResult(returncode=0, stdout=out, stderr="", elapsed_s=0.01, timed_out=False)


def build_agent_runner(runner_cfg: RunnerConfig, accounts_cfg: AccountsConfig) -> AgentRunner:
    if runner_cfg.backend == "agy":
        return AgyCLIRunner(runner_cfg, accounts_cfg)
    if runner_cfg.backend == "gemini":
        return GeminiCLIRunner(runner_cfg, accounts_cfg)
    raise ValueError(
        f"Unsupported runner backend {runner_cfg.backend!r}. Expected 'agy' or 'gemini' (or inject MockAgentRunner)."
    )
