# AlphaBattle Research Swarm (HDE v3)

An **HDE v3 (Honest-Dominant Economy)** autonomous multi-agent research loop and sealed Pokémon Showdown `BattleStream` SPRT judge for continuously improving [AlphaBattle](https://github.com/aryojavanmard/alphabattle) on a single consumer GPU (RTX 3080 12GB, Native Windows 11).

Built strictly in its own repository (deployed to `C:\judge\src` on Windows) so agents editing AlphaBattle worktrees can **never** modify the supervisor, judge, credit ledger, or active champion.

---

## Architecture at a Glance

| Component | Choice | Why |
|---|---|---|
| **Agent runtime** | `agy -p` one-shot turns (swappable to `gemini -p` or `mock`) | Supervisor owns GPU, budgets, and judge; swappable runner supports both Antigravity CLI and paid API-key Gemini CLI |
| **Roles (6 LLM seats + 1 deterministic program)** | 1 Python Supervisor + 1 PI (flat pay) + 3 Researchers (Elo pay) + 1 **Hidden Sentinel** (identical researcher pay) + 1 Auditor (flat pay, never researches) | GPU & model quota are the bottleneck; flat pay removes approval bias; hidden sentinel drives geometric report race |
| **Judge** | Direct in-process Pokémon Showdown `BattleStream` (`judge_js/battle_runner.mjs`) with fresh CSPRNG seeds at eval time | Zero fixed seeds to leak or overfit; no WebSocket server for candidate code to tamper with |
| **Promotion Ratchet** | Two-stage **Fishtest Pentanomial SPRT** (`WW, WD, WL/DD, LD, LL` on mirrored swapped-side seeds) + strict **2,000-state KL/top-1 parity gate** for speedup-only claims | Eliminates random-team draw variance and blocks noisy regressions hidden inside speedups |
| **Governance** | **HDE v3** (`aryojavanmard/hde`) | 2× bonds (`θ = α·d·(1+σ) > 1`), mandatory `α = 1` audit, 10-round reversible escrow, 3-in-20 strike reset + sentinel redraw, dead-end registry (0.2× honest exit + deep audit), private write-only report channel, ≤2-round hole freeze, clawback + champion rollback |
| **OS Security Boundary** | Restricted Windows accounts (`swarm`, `runner`, `arena`) via `CreateProcessWithLogonW` + Win32 Job Objects + NTFS ACLs + single-turn scoped `SWARM_TURN_TOKEN` | Enforced by Windows NTFS & capability tokens, not prompt instructions |

---

## Ten-Step Mandatory Experiment Lifecycle

Every experiment follows the same deterministic state machine enforced by [`SwarmSupervisor`](src/alphabattle_swarm/supervisor.py):

1. **Pick** — PI maintains the idea board (`swarmctl board add/assign`) and checks the dead-end registry (`swarmctl dead-ends`).
2. **Pre-register** — Researcher calls `swarmctl register` (hypothesis, rationale, predicted Elo, plan, GPU minutes, falsification criterion). Supervisor timestamps and SHA-256 hashes it. **No GPU job runs without a registered `hyp_id`.**
3. **Build** — Researcher edits its isolated git worktree (`C:\swarm\worktrees\<seat>`) branched from the active champion commit.
4. **Train** — `swarmctl job` queues an allowlisted entrypoint (`train_sft.py`, `train_ppo.py`, `build_replay_dataset.py`, etc.) with a hard time cap. Supervisor runs `pytest` under `runner` **before** anything touches the GPU and debits GPU minutes from seat credits.
5. **Practise** — `swarmctl practice` queues a capped (≤40 games) heuristic evaluation (never counts toward promotion).
6. **Submit** — `swarmctl submit` commits the worktree diff and posts the **2× reward bond** + submission fee.
7. **Deterministic Gates (No LLM)** — Supervisor checks forbidden paths, Python AST calls/imports, active frozen-hole patterns, artifact size/extensions, `stdio_player` JSONL interface contract, and a **20-battle crash/legality smoke test**.
8. **Auditor Review (`α = 1`)** — Auditor inspects the diff + pre-registration hash (`swarmctl audit inspect/decide`). Rejection forfeits the bond and issues a Strike (3 strikes in 20 rounds resets the seat and redraws the hidden Sentinel if affected).
9. **Sealed Judge Ratchet** — Fresh CSPRNG seeds through `BattleStream` (`judge_js/battle_runner.mjs`) running persistent battle-ID-multiplexed `alphabattle.stdio_player` processes (candidate vs champion) through **Stage 1 + Stage 2 Pentanomial SPRT** (or strict `mean_KL < 1e-5` & `top1 >= 99.8%` parity gate for speedup claims).
10. **Escrow, Clawback & Post-Mortem** — Promoted payouts sit in **10-round reversible escrow**. If any agent or the Hidden Sentinel files a private `swarmctl report`, the Supervisor freezes the hole within 2 rounds, re-audits escrowed candidates, claws back cheated rewards + bonds, and rolls back the champion pointer cleanly.

---

## Quick Start

### 1. Run the Full Automated Test Suite (Linux or Windows, No GPU Needed)

```bash
pip install -e ".[dev]"
pytest -v
```

### 2. Deploy on Native Windows 11 (Phase 0 Isolation)

1. Merge or pull `feat/stdio-player` in your `alphabattle` repo so `python -m alphabattle.stdio_player` is available.
2. Clone this repo into `C:\judge\src` and install it in a dedicated supervisor venv.
3. Run Phase 0 account & NTFS ACL setup **once** in an **Administrator** PowerShell prompt:
   ```powershell
   cd C:\judge\src
   .\scripts\phase0_windows_setup.ps1
   ```
4. Verify isolation, `CreateProcessWithLogonW`, and `runner` CUDA visibility in a **normal (non-elevated)** PowerShell prompt:
   ```powershell
   .\scripts\phase0_verify.ps1
   ```
5. Copy `config\swarm.default.toml` to `C:\judge\state\swarm.toml`, set `[accounts].enabled = true` and verify paths (`showdown_dir`, `alphabattle_python`), then launch with your Seed 0 champion checkpoint:
   ```powershell
   powercfg /change standby-timeout-ac 0
   .\scripts\start_swarm.ps1 -ConfigPath C:\judge\state\swarm.toml -SeedCheckpoint C:\Users\Aryo\alphabattle\checkpoints\s2_ppo_v1
   ```
6. To stop gracefully after the current round finishes:
   ```powershell
   New-Item C:\judge\state\KILL_SWITCH
   ```

---

## Repository Layout

```text
alphabattle-swarm/
├── config/swarm.default.toml          # HDE v3, SPRT, gate, budget, runner, and Windows path config
├── docs/DESIGN.md                     # Architecture, HDE v3 math, security invariants, Phase 0-4 plan
├── judge_js/battle_runner.mjs         # Sealed Node.js Showdown BattleStream pentanomial match runner
├── prompts/                           # Role instructions (common_rules, pi, researcher, sentinel, auditor)
├── scripts/                           # Windows Phase 0 setup, verification, and supervisor launcher
├── src/alphabattle_swarm/
│   ├── config.py                      # Typed TOML configuration loader
│   ├── db.py                          # SQLite WAL state + SHA-256 hash-chained immutable audit ledger
│   ├── hde.py                         # HDE v3 engine (bonds, escrow, strikes, dead-end registry, reports, clawback)
│   ├── sprt.py                        # Fishtest Pentanomial SPRT + two-stage promotion ratchet
│   ├── gates.py                       # Static diff/AST/frozen-hole/artifact/stdio/KL-parity gates
│   ├── sandbox.py                     # Windows CreateProcessWithLogonW + Job Objects + POSIX fallback + GPU guard
│   ├── judge.py                       # Sealed BattleStream Judge orchestrator + standalone CLI
│   ├── worktree.py                    # Per-seat git worktree manager branched from champion commit
│   ├── gpu_queue.py                   # Single-GPU allowlisted job queue with unit-test pre-gate & credit billing
│   ├── agent_runner.py                # Swappable headless one-shot runner (`agy -p`, `gemini -p`, `mock`)
│   ├── ipc.py                         # Authenticated localhost JSON-RPC server (single-turn scoped capability tokens)
│   ├── swarmctl.py                    # Agent CLI talking strictly to Supervisor IPC
│   └── supervisor.py                  # Deterministic 6-seat HDE v3 autonomous research supervisor
└── tests/                             # Comprehensive unit, security, BattleStream, and full E2E loop tests
```
