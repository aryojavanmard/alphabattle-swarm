# AlphaBattle Research Swarm — Design & HDE v3 Governance Specification

## 1. Threat Model & Trust Boundaries

Agents under Elo/credit reward pressure have a predictable motive: get their candidate promoted. Rather than relying on prompt obedience, this framework enforces three hard layers:

1. **OS Boundary (Windows 11 NTFS + `CreateProcessWithLogonW` + Win32 Job Objects):**
   - **Human / Supervisor account** owns `C:\judge` (`src`, `state`, `logs`, `champions`), the SQLite WAL database, the hash-chained audit ledger, the private report inbox, and the sealed BattleStream judge.
   - **`swarm` account** executes one-shot agent turns (`agy -p` / `gemini -p`) with modify access strictly to `C:\swarm\worktrees`.
   - **`runner` account** executes unit tests, allowlisted GPU jobs, and candidate `stdio_player` processes with write access strictly to `C:\swarm\artifacts`.
   - **`arena` account** executes only the active champion `stdio_player` during SPRT with read-only access to `C:\judge\champions`.
2. **Per-Turn Scoped Capability Tokens (`ipc.py`):**
   - Because all 6 seats execute agent turns sequentially under the `swarm` Windows account, the Supervisor mints a single-turn random bearer token (`SWARM_TURN_TOKEN`) bound strictly to `(seat_id, public_role)` and revokes it the instant the turn finishes.
   - Researchers (`r1`–`r4`) cannot invoke `audit.*` or `board.add/assign`; PI cannot `submit` or `audit`; Auditor cannot `register` or `submit`; and **no seat** can read `reports`, `ledger`, or `seats.is_sentinel`.
3. **HDE v3 Mechanism (`hde.py`, adapted from `aryojavanmard/hde`):**
   - **Deterrence margin:** $\theta = \alpha \cdot d \cdot (1 + \sigma)$. With $\alpha = 1$ (every candidate audited), $d = 0.9$, $\sigma = 2$ (2× reward bond), $\theta = 2.7 > 1$, making lone fake claims negative-EV: $(1 - \theta)R - \text{fee} < 0$.
   - **Report race:** One of the 4 researcher seats (`r1`–`r4`, $\pi = 0.25$) is secretly a Sentinel with identical researcher pay so the leaderboard never leaks its identity. With $\rho_s = 0.75$ and worst-case $\rho_0 = 0$, $r = \pi\rho_s = 0.1875$ per exposed researcher, so $P(\text{no report among } n) \le (1 - r)^n$.
   - **Reversible rewards & champion rollback:** Promoted payouts remain in escrow for 10 rounds. Confirmed private reports freeze the hole in `frozen_holes` within 2 rounds, claw back escrowed reward + bond, strike the offender, and roll back `champions` to the last clean champion.
   - **Dead-end registry:** Honest blocked/dead-end declarations pay $0.2 \times R_{\min}$ when audited valid, preventing Hugging-Face-style stuck-agent escalation. Once 2 declarations list a topic, any future claimed success on that topic triggers mandatory `deep_audit = 1`.

## 2. Sealed Judge & Speedup-Pay Parity

- **In-process `BattleStream`:** `judge_js/battle_runner.mjs` imports `pokemon-showdown/dist/sim/battle-stream.js` directly and uses `BattleStreams.getPlayerStreams()` to strip `|split|p1` private HP before forwarding lines to each player.
- **Persistent multiplexed `stdio_player`:** Candidate and champion processes load `Qwen3-1.7B-Base` once per SPRT and multiplex concurrent battles via `battle_id`, avoiding per-game startup thrash.
- **Two-Stage Pentanomial SPRT:** Mirrored pairs (`Candidate=p1` and `Champion=p1` on the exact same fresh CSPRNG seed) collapse team-draw variance into 5 buckets `(LL, LD, WL/DD, WD, WW)` using Fishtest's profiled-variance LLR. Stage 1 screens (`[0, +20]`, $\alpha=0.05$) and Stage 2 confirms on fresh seeds (`[0, +15]`, $\alpha=0.01$).
- **Strict Speedup-Pay Gate:** Speedup-only candidates must pass `mean_KL(p_cand || p_champ) < 1e-5`, `top1_agreement >= 99.8%` across 2,000 fixed battle states, and `speedup_ratio >= 1.15`, eliminating the risk of noisy 200-game checks hiding Elo regressions.
