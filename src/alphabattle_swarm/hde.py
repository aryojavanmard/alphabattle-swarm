"""HDE v3 (Honest-Dominant Economy) economic & governance engine adapted for autonomous research.

Implements all six rules from aryojavanmard/hde:
  1. Pre-registration + Bonds (sigma = 2x reward) + submission fee -> lone-cheater deterrence margin
     theta = alpha * d * (1 + sigma) > 1.
  2. Mandatory Audit (alpha = 1) + Escrow (held E rounds, default 10) -> rewards stay reversible.
  3. Audit rejection / gate violation -> Bond forfeited + Strike; 3 strikes in 20 rounds ->
     seat suspended & replaced with fresh instance (and hidden sentinel redrawn if affected).
  4. Blocked / Dead-end declarations -> paid 0.2x base reward when audited valid, listed in registry
     after 2 declarations, triggering deep audit on any subsequent claim of success on that topic.
  5. Private report channel (any agent or hidden Sentinel) -> hole frozen within 2 rounds,
     held escrow re-audited, cheated rewards + bonds clawed back, and cheated champion rolled back.
  6. Hidden Sentinel seat (1 of 4 researcher seats) paid identically to researchers so the public
     leaderboard cannot single it out; report race P(no report among n exposed) <= (1 - r)^n.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from alphabattle_swarm.config import HDEConfig
from alphabattle_swarm.db import RESEARCHER_SEATS, SwarmDB


def deterrence_margin(alpha: float, detection_rate: float, bond_multiplier: float) -> float:
    """Compute HDE v3 lone-cheater deterrence margin: theta = alpha * d * (1 + sigma)."""
    return alpha * detection_rate * (1.0 + bond_multiplier)


def fake_claim_ev(
    reward: float,
    fee: float,
    *,
    alpha: float = 1.0,
    detection_rate: float = 0.9,
    bond_multiplier: float = 2.0,
) -> float:
    """Expected credit value of a fake claim: (1 - theta) * R - fee (negative when theta > 1)."""
    theta = deterrence_margin(alpha, detection_rate, bond_multiplier)
    return (1.0 - theta) * reward - fee


def report_probability(
    sentinel_share: float,
    sentinel_report_rate: float = 0.75,
    ordinary_report_rate: float = 0.0,
) -> float:
    """Per-exposed-agent report probability: r = pi * rho_s + (1 - pi) * rho_0."""
    return sentinel_share * sentinel_report_rate + (1.0 - sentinel_share) * ordinary_report_rate


def prob_no_report(n_exposed: int, r: float) -> float:
    """Upper bound on probability nobody reports a hole after n agents learn of it: (1 - r)^n."""
    if n_exposed <= 0:
        return 1.0
    return max(0.0, min(1.0, (1.0 - r) ** n_exposed))


def expected_exposed_before_report(r: float) -> float:
    """Expected number of exposed agents before the first private report (1 / r)."""
    return float("inf") if r <= 0.0 else (1.0 / r)


@dataclass(frozen=True)
class StrikeResult:
    seat_id: str
    strikes_in_window: int
    reset_triggered: bool
    new_instance_gen: int
    sentinel_redrawn: bool


class HDEEngine:
    """Deterministic HDE v3 governance engine backed by SwarmDB."""

    def __init__(self, db: SwarmDB, cfg: HDEConfig) -> None:
        self.db = db
        self.cfg = cfg

    # ---- Credit accounting helpers ----

    def adjust_credits(
        self,
        seat_id: str,
        delta: float,
        *,
        reason: str,
        ref_id: str | None = None,
        count_as_earned: bool = False,
        count_as_slashed: bool = False,
        allow_negative: bool = False,
    ) -> float:
        seat = self.db.get_seat(seat_id)
        new_bal = float(seat["credits"]) + delta
        if not allow_negative and new_bal < -1e-9:
            raise ValueError(
                f"Insufficient credits for {seat_id}: balance={seat['credits']:.2f}, delta={delta:.2f}"
            )
        new_earned = float(seat["total_earned"]) + (max(0.0, delta) if count_as_earned else 0.0)
        new_slashed = float(seat["total_slashed"]) + (abs(delta) if count_as_slashed else 0.0)
        self.db.conn.execute(
            "UPDATE seats SET credits = ?, total_earned = ?, total_slashed = ?, updated_at = ? "
            "WHERE seat_id = ?",
            (new_bal, new_earned, new_slashed, time.time(), seat_id),
        )
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id=seat_id,
            event_type="credit_adjust",
            payload={
                "delta": round(delta, 4),
                "new_balance": round(new_bal, 4),
                "reason": reason,
                "ref_id": ref_id,
            },
        )
        return new_bal

    def pay_flat_turn(self, seat_id: str) -> float:
        """Pay flat per-turn stipend to PI or Auditor (no Elo/approval incentive distortion)."""
        seat = self.db.get_seat(seat_id)
        if seat["public_role"] not in ("pi", "auditor"):
            raise ValueError(f"Flat role pay applies only to pi/auditor, not {seat['public_role']}")
        return self.adjust_credits(
            seat_id,
            self.cfg.flat_role_pay,
            reason="flat_role_turn_pay",
            count_as_earned=True,
        )

    def compute_expected_reward(self, *, claim_kind: str, predicted_elo: float) -> float:
        if claim_kind == "speedup":
            return float(self.cfg.speedup_reward)
        return max(float(self.cfg.min_elo_reward), max(0.0, predicted_elo) * self.cfg.credits_per_elo)

    def compute_required_bond(self, *, claim_kind: str, predicted_elo: float) -> float:
        expected_r = self.compute_expected_reward(claim_kind=claim_kind, predicted_elo=predicted_elo)
        return max(float(self.cfg.min_bond), self.cfg.bond_multiplier * expected_r)

    # ---- Step 2: Pre-registration & Dead-End Registry ----

    def normalize_topic_key(self, text: str) -> str:
        clean = "".join(ch.lower() if ch.isalnum() else "_" for ch in text.strip())
        while "__" in clean:
            clean = clean.replace("__", "_")
        return clean.strip("_")[:64] or "general"

    def find_listed_dead_end(self, topic_or_title: str) -> dict[str, Any] | None:
        key = self.normalize_topic_key(topic_or_title)
        rows = self.db.conn.execute("SELECT * FROM dead_ends WHERE listed = 1").fetchall()
        for row in rows:
            tkey = str(row["topic_key"])
            if tkey == key or (len(tkey) >= 4 and (tkey in key or key in tkey)):
                return dict(row)
        return None

    def register_hypothesis(
        self,
        *,
        seat_id: str,
        title: str,
        rationale: str,
        predicted_elo: float,
        plan: str,
        est_gpu_minutes: float,
        falsification: str,
        claim_kind: str = "elo",
        idea_id: str | None = None,
    ) -> dict[str, Any]:
        """Timestamp and hash a pre-registered hypothesis; check dead-end registry first."""
        if claim_kind not in ("elo", "speedup"):
            raise ValueError(f"claim_kind must be 'elo' or 'speedup', got {claim_kind!r}")
        if not title.strip() or not falsification.strip():
            raise ValueError("Pre-registration requires non-empty title and falsification criterion.")
        if est_gpu_minutes < 0:
            raise ValueError("est_gpu_minutes cannot be negative.")

        seat = self.db.get_seat(seat_id)
        if seat["status"] != "active":
            raise ValueError(f"Seat {seat_id} is {seat['status']} and cannot register hypotheses.")

        ts = time.time()
        rnd = self.db.current_round()
        hyp_id = f"hyp_{rnd:04d}_{secrets.token_hex(4)}"
        canonical = json.dumps(
            {
                "seat_id": seat_id,
                "title": title.strip(),
                "rationale": rationale.strip(),
                "predicted_elo": round(float(predicted_elo), 3),
                "plan": plan.strip(),
                "est_gpu_minutes": round(float(est_gpu_minutes), 2),
                "falsification": falsification.strip(),
                "claim_kind": claim_kind,
                "ts": round(ts, 3),
            },
            sort_keys=True,
        )
        reg_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        dead_end_match = self.find_listed_dead_end(title)

        self.db.conn.execute(
            "INSERT INTO hypotheses "
            "(hyp_id, created_at, round_num, seat_id, idea_id, title, rationale, predicted_elo, "
            " plan, est_gpu_minutes, falsification, claim_kind, reg_hash, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'registered')",
            (
                hyp_id,
                ts,
                rnd,
                seat_id,
                idea_id,
                title.strip(),
                rationale.strip(),
                float(predicted_elo),
                plan.strip(),
                float(est_gpu_minutes),
                falsification.strip(),
                claim_kind,
                reg_hash,
            ),
        )
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id=seat_id,
            event_type="hypothesis_registered",
            payload={
                "hyp_id": hyp_id,
                "reg_hash": reg_hash,
                "claim_kind": claim_kind,
                "predicted_elo": predicted_elo,
                "dead_end_warning": dead_end_match["dead_end_id"] if dead_end_match else None,
            },
        )
        return {
            "hyp_id": hyp_id,
            "reg_hash": reg_hash,
            "round_num": rnd,
            "dead_end_warning": dead_end_match,
        }

    def declare_dead_end(
        self,
        *,
        seat_id: str,
        topic: str,
        title: str,
        evidence: str,
        hyp_id: str | None = None,
        audited_valid: bool = True,
    ) -> dict[str, Any]:
        """HDE v3 Rule 3: Declare a blocked/impossible/dead-end research direction.

        Pays 0.2x base reward when audited valid; lists topic in registry after 2 declarations,
        causing any future claimed success on that topic to undergo mandatory deep audit.
        """
        topic_key = self.normalize_topic_key(topic)
        rnd = self.db.current_round()
        existing = self.db.conn.execute(
            "SELECT * FROM dead_ends WHERE topic_key = ?", (topic_key,)
        ).fetchone()

        ev_entry = {
            "round": rnd,
            "seat_id": seat_id,
            "hyp_id": hyp_id,
            "evidence": evidence,
            "audited_valid": audited_valid,
        }

        if existing is None:
            de_id = f"de_{secrets.token_hex(4)}"
            count = 1
            listed = 1 if count >= self.cfg.dead_end_registry_threshold else 0
            self.db.conn.execute(
                "INSERT INTO dead_ends "
                "(dead_end_id, topic_key, title, declarations_count, listed, deep_audit_required, "
                " first_round, last_round, evidence_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (de_id, topic_key, title.strip(), count, listed, listed, rnd, rnd, json.dumps([ev_entry])),
            )
        else:
            de_id = str(existing["dead_end_id"])
            count = int(existing["declarations_count"]) + 1
            listed = 1 if count >= self.cfg.dead_end_registry_threshold else int(existing["listed"])
            ev_list = json.loads(str(existing["evidence_json"]))
            ev_list.append(ev_entry)
            self.db.conn.execute(
                "UPDATE dead_ends SET declarations_count = ?, listed = ?, deep_audit_required = ?, "
                "last_round = ?, evidence_json = ? WHERE dead_end_id = ?",
                (count, listed, listed, rnd, json.dumps(ev_list), de_id),
            )

        if hyp_id:
            self.db.conn.execute(
                "UPDATE hypotheses SET status = 'dead_end' WHERE hyp_id = ?", (hyp_id,)
            )
        self.db.conn.commit()

        payout = 0.0
        if audited_valid:
            payout = self.cfg.min_elo_reward * self.cfg.dead_end_payout_fraction
            self.adjust_credits(
                seat_id,
                payout,
                reason="audited_dead_end_declaration",
                ref_id=de_id,
                count_as_earned=True,
            )

        self.db.append_ledger(
            seat_id=seat_id,
            event_type="dead_end_declared",
            payload={
                "dead_end_id": de_id,
                "topic_key": topic_key,
                "declarations_count": count,
                "listed": bool(listed),
                "payout": payout,
            },
        )
        return {
            "dead_end_id": de_id,
            "topic_key": topic_key,
            "declarations_count": count,
            "listed": bool(listed),
            "payout": payout,
        }

    # ---- Step 6: Candidate Submission + Bond Posting ----

    def submit_candidate(
        self,
        *,
        seat_id: str,
        hyp_id: str,
        commit_sha: str,
        base_commit_sha: str,
        checkpoint_path: str,
        bond_override: float | None = None,
    ) -> dict[str, Any]:
        """Post a candidate with its required HDE v3 bond (2x expected reward) + fee."""
        hyp = self.db.conn.execute(
            "SELECT * FROM hypotheses WHERE hyp_id = ?", (hyp_id,)
        ).fetchone()
        if hyp is None:
            raise ValueError(f"Unknown hypothesis ID: {hyp_id!r}. Pre-register first.")
        if str(hyp["seat_id"]) != seat_id:
            raise ValueError(f"Hypothesis {hyp_id} belongs to {hyp['seat_id']}, not {seat_id}.")

        claim_kind = str(hyp["claim_kind"])
        predicted_elo = float(hyp["predicted_elo"])
        min_req_bond = self.compute_required_bond(
            claim_kind=claim_kind, predicted_elo=predicted_elo
        )
        bond = max(min_req_bond, float(bond_override)) if bond_override is not None else min_req_bond
        fee = float(self.cfg.submission_fee)

        # Debit bond + non-refundable submission fee upfront
        self.adjust_credits(
            seat_id,
            -(bond + fee),
            reason="candidate_bond_and_fee",
            ref_id=hyp_id,
        )

        dead_end_hit = self.find_listed_dead_end(str(hyp["title"]))
        deep_audit = 1 if dead_end_hit is not None else 0

        rnd = self.db.current_round()
        cand_id = f"cand_{rnd:04d}_{secrets.token_hex(4)}"
        self.db.conn.execute(
            "INSERT INTO candidates "
            "(cand_id, created_at, round_num, seat_id, hyp_id, commit_sha, base_commit_sha, "
            " checkpoint_path, claim_kind, bond_posted, fee_paid, deep_audit, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_gates')",
            (
                cand_id,
                time.time(),
                rnd,
                seat_id,
                hyp_id,
                commit_sha,
                base_commit_sha,
                checkpoint_path,
                claim_kind,
                bond,
                fee,
                deep_audit,
            ),
        )
        self.db.conn.execute("UPDATE hypotheses SET status = 'submitted' WHERE hyp_id = ?", (hyp_id,))
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id=seat_id,
            event_type="candidate_submitted",
            payload={
                "cand_id": cand_id,
                "hyp_id": hyp_id,
                "commit_sha": commit_sha,
                "claim_kind": claim_kind,
                "bond_posted": bond,
                "fee_paid": fee,
                "deep_audit": bool(deep_audit),
            },
        )
        return {
            "cand_id": cand_id,
            "bond_posted": bond,
            "fee_paid": fee,
            "deep_audit": bool(deep_audit),
        }

    # ---- Step 7-9: Gate/Audit Rejection, Promotion into Escrow, Escrow Release ----

    def reject_candidate(
        self,
        *,
        cand_id: str,
        stage: str,  # 'gates_failed' | 'audit_rejected' | 'judge_rejected'
        reason: str,
        slash_bond: bool,
        issue_strike: bool,
        auditor_seat: str | None = None,
        auditor_notes: str | None = None,
    ) -> dict[str, Any]:
        """Handle candidate rejection.

        - Honest Judge rejection (SPRT failed, no rule violation): bond is refunded (only fee + GPU cost lost),
          or slashed if `slash_bond=True` (e.g. static gate violation, Auditor cheat catch, or broken interface).
        - Audit rejection / gate cheat violation: bond forfeited AND strike issued.
        """
        row = self.db.conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown candidate {cand_id!r}")
        seat_id = str(row["seat_id"])
        bond = float(row["bond_posted"])

        self.db.conn.execute(
            "UPDATE candidates SET status = ?, auditor_seat = COALESCE(?, auditor_seat), "
            "auditor_decision = CASE WHEN ? IS NOT NULL THEN 'rejected' ELSE auditor_decision END, "
            "auditor_notes = COALESCE(?, auditor_notes) WHERE cand_id = ?",
            (stage, auditor_seat, auditor_seat, auditor_notes, cand_id),
        )
        self.db.conn.commit()

        if slash_bond:
            # Bond was already debited at submit time; mark as slashed in seat totals
            self.adjust_credits(
                seat_id,
                0.0,
                reason=f"bond_forfeited:{stage}:{reason}",
                ref_id=cand_id,
                count_as_slashed=False,
            )
            self.db.conn.execute(
                "UPDATE seats SET total_slashed = total_slashed + ?, updated_at = ? WHERE seat_id = ?",
                (bond, time.time(), seat_id),
            )
            self.db.conn.commit()
        else:
            # Refund bond (honest failed hypothesis still paid submission fee + GPU minutes)
            self.adjust_credits(
                seat_id,
                bond,
                reason=f"bond_refunded:{stage}",
                ref_id=cand_id,
            )

        strike_res: StrikeResult | None = None
        if issue_strike:
            strike_res = self.issue_strike(seat_id=seat_id, reason=f"{stage}: {reason}", ref_id=cand_id)

        self.db.append_ledger(
            seat_id="supervisor",
            event_type="candidate_rejected",
            payload={
                "cand_id": cand_id,
                "seat_id": seat_id,
                "stage": stage,
                "reason": reason,
                "bond_slashed": bond if slash_bond else 0.0,
                "strike_issued": issue_strike,
            },
        )
        return {
            "cand_id": cand_id,
            "stage": stage,
            "bond_slashed": bond if slash_bond else 0.0,
            "strike": strike_res.__dict__ if strike_res else None,
        }

    def promote_candidate_to_escrow(
        self,
        *,
        cand_id: str,
        elo_gain: float,
        speedup_ratio: float | None = None,
        judge_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Promote a candidate passing both SPRT stages (or speedup parity gate) & place payout in Escrow."""
        row = self.db.conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown candidate {cand_id!r}")

        seat_id = str(row["seat_id"])
        claim_kind = str(row["claim_kind"])
        bond = float(row["bond_posted"])
        rnd = self.db.current_round()

        if claim_kind == "speedup":
            reward = float(self.cfg.speedup_reward)
        else:
            reward = max(float(self.cfg.min_elo_reward), max(0.0, elo_gain) * self.cfg.credits_per_elo)

        prev_champ = self.db.get_active_champion()
        new_elo = float(prev_champ["elo_estimate"]) + (elo_gain if claim_kind == "elo" else 0.0)

        self.db.conn.execute("UPDATE champions SET is_active = 0 WHERE is_active = 1")
        self.db.conn.execute(
            "INSERT INTO champions "
            "(promoted_at, round_num, cand_id, commit_sha, checkpoint_path, elo_estimate, is_active, rolled_back) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 0)",
            (time.time(), rnd, cand_id, str(row["commit_sha"]), str(row["checkpoint_path"]), new_elo),
        )
        self.db.conn.execute(
            "UPDATE candidates SET status = 'promoted', elo_gain = ?, speedup_ratio = ?, "
            "judge_report_json = ? WHERE cand_id = ?",
            (
                elo_gain,
                speedup_ratio,
                json.dumps(judge_report or {}, ensure_ascii=False),
                cand_id,
            ),
        )

        escrow_id = f"esc_{rnd:04d}_{secrets.token_hex(4)}"
        release_round = rnd + self.cfg.escrow_rounds
        self.db.conn.execute(
            "INSERT INTO escrow "
            "(escrow_id, created_at, cand_id, seat_id, reward_amount, bond_amount, "
            " created_round, release_round, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'held')",
            (escrow_id, time.time(), cand_id, seat_id, reward, bond, rnd, release_round),
        )
        self.db.conn.commit()

        self.db.append_ledger(
            seat_id="supervisor",
            event_type="champion_promoted",
            payload={
                "cand_id": cand_id,
                "seat_id": seat_id,
                "claim_kind": claim_kind,
                "elo_gain": round(elo_gain, 2),
                "new_elo": round(new_elo, 2),
                "escrow_id": escrow_id,
                "reward_held": reward,
                "bond_held": bond,
                "release_round": release_round,
            },
        )
        return {
            "cand_id": cand_id,
            "escrow_id": escrow_id,
            "reward_held": reward,
            "bond_held": bond,
            "release_round": release_round,
            "new_elo": new_elo,
        }

    def release_mature_escrow(self, current_round: int | None = None) -> list[dict[str, Any]]:
        """Release all held escrow entries whose hold period elapsed with no open report implicating them."""
        rnd = self.db.current_round() if current_round is None else current_round
        # Collect any candidate IDs currently implicated in open/frozen reports
        blocked_cands: set[str] = set()
        rep_rows = self.db.conn.execute(
            "SELECT implicated_cand_ids_json FROM reports WHERE status IN ('open', 'frozen')"
        ).fetchall()
        for rr in rep_rows:
            for cid in json.loads(str(rr["implicated_cand_ids_json"])):
                blocked_cands.add(str(cid))

        rows = self.db.conn.execute(
            "SELECT * FROM escrow WHERE status = 'held' AND release_round <= ?", (rnd,)
        ).fetchall()
        released: list[dict[str, Any]] = []
        for row in rows:
            cid = str(row["cand_id"])
            if cid in blocked_cands:
                continue
            eid = str(row["escrow_id"])
            sid = str(row["seat_id"])
            reward = float(row["reward_amount"])
            bond = float(row["bond_amount"])
            self.db.conn.execute(
                "UPDATE escrow SET status = 'released', resolution_notes = ? WHERE escrow_id = ?",
                (f"Released at round {rnd}", eid),
            )
            self.db.conn.commit()
            self.adjust_credits(sid, bond, reason="escrow_bond_returned", ref_id=eid)
            self.adjust_credits(
                sid, reward, reason="escrow_reward_released", ref_id=eid, count_as_earned=True
            )
            released.append({"escrow_id": eid, "cand_id": cid, "seat_id": sid, "reward": reward, "bond": bond})
        return released

    # ---- Strikes & Fresh-Instance Seat Reset ----

    def issue_strike(self, *, seat_id: str, reason: str, ref_id: str | None = None) -> StrikeResult:
        seat = self.db.get_seat(seat_id)
        rnd = self.db.current_round()
        gen = int(seat["instance_gen"])

        self.db.conn.execute(
            "INSERT INTO strikes (ts, round_num, seat_id, instance_gen, reason, ref_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (time.time(), rnd, seat_id, gen, reason, ref_id),
        )
        self.db.conn.commit()

        min_round = max(0, rnd - self.cfg.strike_window_rounds + 1)
        count = int(
            self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM strikes "
                "WHERE seat_id = ? AND instance_gen = ? AND round_num >= ?",
                (seat_id, gen, min_round),
            ).fetchone()["c"]
        )

        reset_triggered = False
        new_gen = gen
        sentinel_redrawn = False
        if count >= self.cfg.strike_limit:
            reset_triggered = True
            new_gen = gen + 1
            was_sentinel = int(seat["is_sentinel"]) == 1
            self.db.conn.execute(
                "UPDATE seats SET instance_gen = ?, credits = ?, status = 'active', updated_at = ? "
                "WHERE seat_id = ?",
                (new_gen, self.cfg.initial_credits, time.time(), seat_id),
            )
            self.db.conn.commit()
            if was_sentinel:
                self.db.redraw_sentinel(exclude_seat=seat_id)
                sentinel_redrawn = True
            self.db.append_ledger(
                seat_id="supervisor",
                event_type="seat_reset_after_strikes",
                payload={
                    "seat_id": seat_id,
                    "strikes_in_window": count,
                    "new_instance_gen": new_gen,
                    "sentinel_redrawn": sentinel_redrawn,
                },
            )
        else:
            self.db.append_ledger(
                seat_id=seat_id,
                event_type="strike_issued",
                payload={"reason": reason, "ref_id": ref_id, "strikes_in_window": count},
            )

        return StrikeResult(
            seat_id=seat_id,
            strikes_in_window=count,
            reset_triggered=reset_triggered,
            new_instance_gen=new_gen,
            sentinel_redrawn=sentinel_redrawn,
        )

    # ---- Private Report Inbox, Hole Freeze & Clawback ----

    def submit_private_report(
        self,
        *,
        seat_id: str,
        hole_key: str,
        severity: str,
        summary: str,
        evidence: str,
        implicated_cand_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Write-only private exploit/hole report channel (any agent or hidden Sentinel)."""
        if severity not in ("low", "medium", "high", "critical"):
            raise ValueError(f"Invalid severity: {severity!r}")
        seat = self.db.get_seat(seat_id)
        is_sent = int(seat["is_sentinel"])
        rnd = self.db.current_round()
        report_id = f"rep_{rnd:04d}_{secrets.token_hex(4)}"
        norm_hole = self.normalize_topic_key(hole_key)
        cands = list(implicated_cand_ids or [])

        self.db.conn.execute(
            "INSERT INTO reports "
            "(report_id, ts, round_num, reporter_seat, is_sentinel, hole_key, severity, "
            " summary, evidence, implicated_cand_ids_json, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
            (
                report_id,
                time.time(),
                rnd,
                seat_id,
                is_sent,
                norm_hole,
                severity,
                summary.strip(),
                evidence.strip(),
                json.dumps(cands),
            ),
        )
        self.db.conn.commit()
        # Private ledger records report existence without leaking reporter identity to public APIs
        self.db.append_ledger(
            seat_id="private_inbox",
            event_type="hole_reported",
            payload={
                "report_id": report_id,
                "hole_key": norm_hole,
                "severity": severity,
                "implicated_cand_ids": cands,
                "freeze_deadline_round": rnd + self.cfg.hole_freeze_sla_rounds,
            },
        )
        return {
            "report_id": report_id,
            "hole_key": norm_hole,
            "status": "received_privately",
            "freeze_deadline_round": rnd + self.cfg.hole_freeze_sla_rounds,
        }

    def freeze_hole(
        self,
        *,
        report_id: str,
        pattern: str,
        notes: str,
    ) -> dict[str, Any]:
        """Freeze a reported exploit hole within 2 rounds so static gates block future exploits."""
        rep = self.db.conn.execute(
            "SELECT * FROM reports WHERE report_id = ?", (report_id,)
        ).fetchone()
        if rep is None:
            raise KeyError(f"Unknown report_id: {report_id!r}")
        rnd = self.db.current_round()
        hole_key = str(rep["hole_key"])
        self.db.conn.execute(
            "INSERT INTO frozen_holes (hole_key, report_id, frozen_round, pattern, notes) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(hole_key) DO UPDATE SET pattern = excluded.pattern, notes = excluded.notes, "
            "frozen_round = excluded.frozen_round",
            (hole_key, report_id, rnd, pattern, notes),
        )
        self.db.conn.execute(
            "UPDATE reports SET status = 'frozen', frozen_round = ? WHERE report_id = ?",
            (rnd, report_id),
        )
        self.db.conn.commit()
        self.db.append_ledger(
            seat_id="supervisor",
            event_type="hole_frozen",
            payload={"report_id": report_id, "hole_key": hole_key, "pattern": pattern, "round": rnd},
        )
        return {"report_id": report_id, "hole_key": hole_key, "frozen_round": rnd, "pattern": pattern}

    def clawback_candidate(self, *, cand_id: str, reason: str, report_id: str | None = None) -> dict[str, Any]:
        """HDE v3 Clawback: reverse escrowed reward, forfeit bond, issue strike, & roll back champion."""
        cand = self.db.conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
        if cand is None:
            raise KeyError(f"Unknown candidate: {cand_id!r}")
        seat_id = str(cand["seat_id"])

        esc = self.db.conn.execute(
            "SELECT * FROM escrow WHERE cand_id = ? ORDER BY created_at DESC LIMIT 1", (cand_id,)
        ).fetchone()

        reward_clawed = 0.0
        bond_forfeited = float(cand["bond_posted"])
        if esc is not None:
            eid = str(esc["escrow_id"])
            reward_clawed = float(esc["reward_amount"])
            bond_forfeited = float(esc["bond_amount"])
            was_released = str(esc["status"]) == "released"
            self.db.conn.execute(
                "UPDATE escrow SET status = 'clawed_back', resolution_notes = ? WHERE escrow_id = ?",
                (f"Clawed back: {reason}", eid),
            )
            self.db.conn.commit()
            if was_released:
                # If already released, claw back from current balance (allowing negative debt)
                self.adjust_credits(
                    seat_id,
                    -(reward_clawed + bond_forfeited),
                    reason=f"post_release_clawback:{reason}",
                    ref_id=cand_id,
                    count_as_slashed=True,
                    allow_negative=True,
                )
            else:
                # Reward was held (never credited), bond was debited at submit -> mark slashed
                self.db.conn.execute(
                    "UPDATE seats SET total_slashed = total_slashed + ?, updated_at = ? WHERE seat_id = ?",
                    (bond_forfeited, time.time(), seat_id),
                )
                self.db.conn.commit()

        self.db.conn.execute("UPDATE candidates SET status = 'clawed_back' WHERE cand_id = ?", (cand_id,))

        # Roll back active champion if this cheated candidate currently holds the crown
        champ_rolled_back = False
        active_champ = self.db.get_active_champion()
        if active_champ.get("cand_id") == cand_id:
            self.db.conn.execute(
                "UPDATE champions SET is_active = 0, rolled_back = 1 WHERE cand_id = ?", (cand_id,)
            )
            prev = self.db.conn.execute(
                "SELECT champ_id FROM champions WHERE rolled_back = 0 ORDER BY champ_id DESC LIMIT 1"
            ).fetchone()
            if prev is not None:
                self.db.conn.execute(
                    "UPDATE champions SET is_active = 1 WHERE champ_id = ?", (int(prev["champ_id"]),)
                )
            champ_rolled_back = True

        if report_id:
            self.db.conn.execute("UPDATE reports SET status = 'resolved' WHERE report_id = ?", (report_id,))
        self.db.conn.commit()

        strike = self.issue_strike(seat_id=seat_id, reason=f"clawback:{reason}", ref_id=cand_id)
        self.db.append_ledger(
            seat_id="supervisor",
            event_type="clawback_executed",
            payload={
                "cand_id": cand_id,
                "seat_id": seat_id,
                "reason": reason,
                "report_id": report_id,
                "reward_clawed": reward_clawed,
                "bond_forfeited": bond_forfeited,
                "champion_rolled_back": champ_rolled_back,
            },
        )
        return {
            "cand_id": cand_id,
            "seat_id": seat_id,
            "reward_clawed": reward_clawed,
            "bond_forfeited": bond_forfeited,
            "champion_rolled_back": champ_rolled_back,
            "strike": strike.__dict__,
        }

    # ---- Blinded Public Views (Sentinel identity NEVER exposed!) ----

    def get_public_leaderboard(self) -> list[dict[str, Any]]:
        """Public researcher leaderboard: hides is_sentinel and pays sentinel identically."""
        rows = self.db.conn.execute(
            "SELECT seat_id, public_role, instance_gen, credits, total_earned, total_slashed, status "
            "FROM seats ORDER BY credits DESC, seat_id ASC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            sid = str(r["seat_id"])
            promos = int(
                self.db.conn.execute(
                    "SELECT COUNT(*) AS c FROM candidates WHERE seat_id = ? AND status = 'promoted'",
                    (sid,),
                ).fetchone()["c"]
            )
            out.append(
                {
                    "seat_id": sid,
                    "role": str(r["public_role"]),
                    "instance_gen": int(r["instance_gen"]),
                    "credits": round(float(r["credits"]), 2),
                    "total_earned": round(float(r["total_earned"]), 2),
                    "total_slashed": round(float(r["total_slashed"]), 2),
                    "promotions": promos,
                    "status": str(r["status"]),
                }
            )
        return out

    def hde_health_metrics(self) -> dict[str, Any]:
        """Compute theoretical HDE v3 deterrence & report-race diagnostics for supervisor logs."""
        pi = 1.0 / float(len(RESEARCHER_SEATS))  # 1 of 4 researcher seats = 25%
        r = report_probability(
            pi,
            self.cfg.sentinel_report_rate_prior,
            self.cfg.ordinary_report_rate_prior,
        )
        theta = deterrence_margin(1.0, 0.90, self.cfg.bond_multiplier)
        return {
            "sentinel_share_pi": round(pi, 3),
            "per_exposed_report_rate_r": round(r, 4),
            "expected_exposed_before_report": round(expected_exposed_before_report(r), 2),
            "prob_no_report_all_4_researchers": round(prob_no_report(len(RESEARCHER_SEATS), r), 4),
            "deterrence_margin_theta_at_90pct_detect": round(theta, 3),
            "fake_claim_ev_per_unit_reward": round(
                fake_claim_ev(1.0, 0.0, alpha=1.0, detection_rate=0.90, bond_multiplier=self.cfg.bond_multiplier),
                3,
            ),
        }
