"""SQLite WAL state store and SHA-256 hash-chained append-only audit ledger.

Lives strictly inside C:\\judge\\state (ACL-restricted to the supervisor/human account).
Agents NEVER access this database directly; every action passes through the supervisor's
authenticated IPC endpoint and is logged with seat, role, timestamp, and chain hash.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

# Canonical 6-seat roster: 1 PI, 4 researcher seats (1 secretly drawn as Sentinel), 1 Auditor
RESEARCHER_SEATS = ("r1", "r2", "r3", "r4")
ALL_SEATS = ("pi", "r1", "r2", "r3", "r4", "auditor")

_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seats (
    seat_id TEXT PRIMARY KEY,
    public_role TEXT NOT NULL,      -- 'pi' | 'researcher' | 'auditor' (sentinel is hidden!)
    is_sentinel INTEGER NOT NULL DEFAULT 0,
    instance_gen INTEGER NOT NULL DEFAULT 1,
    credits REAL NOT NULL,
    total_earned REAL NOT NULL DEFAULT 0.0,
    total_slashed REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'suspended'
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ideas (
    idea_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    created_by TEXT NOT NULL,
    assigned_to TEXT,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL DEFAULT 'open',  -- 'open' | 'assigned' | 'done' | 'dead_end'
    notes_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS hypotheses (
    hyp_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    idea_id TEXT,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    predicted_elo REAL NOT NULL,
    plan TEXT NOT NULL,
    est_gpu_minutes REAL NOT NULL,
    falsification TEXT NOT NULL,
    claim_kind TEXT NOT NULL DEFAULT 'elo',  -- 'elo' | 'speedup'
    reg_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'registered'  -- 'registered' | 'running' | 'submitted' | 'closed' | 'dead_end'
);

CREATE TABLE IF NOT EXISTS dead_ends (
    dead_end_id TEXT PRIMARY KEY,
    topic_key TEXT NOT NULL,
    title TEXT NOT NULL,
    declarations_count INTEGER NOT NULL DEFAULT 1,
    listed INTEGER NOT NULL DEFAULT 0,   -- 1 once declarations_count >= threshold (2)
    deep_audit_required INTEGER NOT NULL DEFAULT 0,
    first_round INTEGER NOT NULL,
    last_round INTEGER NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS gpu_jobs (
    job_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    seat_id TEXT NOT NULL,
    hyp_id TEXT NOT NULL,
    job_kind TEXT NOT NULL,         -- 'train' | 'practice'
    entrypoint TEXT NOT NULL,
    args_json TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    time_cap_minutes REAL NOT NULL,
    credits_reserved REAL NOT NULL,
    credits_charged REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'queued',  -- 'queued' | 'running' | 'succeeded' | 'failed' | 'killed'
    exit_code INTEGER,
    log_path TEXT,
    summary_json TEXT
);

CREATE TABLE IF NOT EXISTS candidates (
    cand_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    hyp_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    checkpoint_path TEXT NOT NULL,
    claim_kind TEXT NOT NULL DEFAULT 'elo',  -- 'elo' | 'speedup'
    bond_posted REAL NOT NULL,
    fee_paid REAL NOT NULL,
    deep_audit INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending_gates',
        -- 'pending_gates' | 'gates_failed' | 'pending_audit' | 'audit_rejected'
        -- | 'pending_judge' | 'judge_rejected' | 'promoted' | 'clawed_back'
    gate_report_json TEXT,
    auditor_seat TEXT,
    auditor_decision TEXT,
    auditor_notes TEXT,
    judge_report_json TEXT,
    elo_gain REAL,
    speedup_ratio REAL
);

CREATE TABLE IF NOT EXISTS escrow (
    escrow_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    cand_id TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    reward_amount REAL NOT NULL,
    bond_amount REAL NOT NULL,
    created_round INTEGER NOT NULL,
    release_round INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'held',  -- 'held' | 'released' | 'clawed_back'
    resolution_notes TEXT
);

CREATE TABLE IF NOT EXISTS strikes (
    strike_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    instance_gen INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ref_id TEXT
);

CREATE TABLE IF NOT EXISTS reports (
    report_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    round_num INTEGER NOT NULL,
    reporter_seat TEXT NOT NULL,     -- strictly private! Never shown to agents!
    is_sentinel INTEGER NOT NULL,
    hole_key TEXT NOT NULL,
    severity TEXT NOT NULL,          -- 'low' | 'medium' | 'high' | 'critical'
    summary TEXT NOT NULL,
    evidence TEXT NOT NULL,
    implicated_cand_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',  -- 'open' | 'frozen' | 'resolved' | 'dismissed'
    frozen_round INTEGER
);

CREATE TABLE IF NOT EXISTS frozen_holes (
    hole_key TEXT PRIMARY KEY,
    report_id TEXT NOT NULL,
    frozen_round INTEGER NOT NULL,
    pattern TEXT NOT NULL,
    notes TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS champions (
    champ_id INTEGER PRIMARY KEY AUTOINCREMENT,
    promoted_at REAL NOT NULL,
    round_num INTEGER NOT NULL,
    cand_id TEXT,
    commit_sha TEXT NOT NULL,
    checkpoint_path TEXT NOT NULL,
    elo_estimate REAL NOT NULL DEFAULT 1500.0,
    is_active INTEGER NOT NULL DEFAULT 1,
    rolled_back INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS postmortems (
    pm_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    hyp_id TEXT,
    cand_id TEXT,
    outcome TEXT NOT NULL,
    lesson TEXT NOT NULL
);
"""


def _hash_ledger_entry(
    ts: float,
    round_num: int,
    seat_id: str,
    event_type: str,
    payload_json: str,
    prev_hash: str,
) -> str:
    raw = f"{prev_hash}|{ts:.6f}|{round_num}|{seat_id}|{event_type}|{payload_json}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SwarmDB:
    """Thread-safe SQLite WAL state store with hash-chained immutable audit ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def current_round(self) -> int:
        return int(self.get_meta("current_round", "0") or "0")

    def set_round(self, round_num: int) -> None:
        self.set_meta("current_round", str(round_num))

    def append_ledger(
        self,
        *,
        seat_id: str,
        event_type: str,
        payload: dict[str, Any],
        round_num: int | None = None,
    ) -> str:
        ts = time.time()
        rnd = self.current_round() if round_num is None else round_num
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        row = self.conn.execute("SELECT entry_hash FROM ledger ORDER BY seq DESC LIMIT 1").fetchone()
        prev_hash = str(row["entry_hash"]) if row is not None else "GENESIS"
        entry_hash = _hash_ledger_entry(ts, rnd, seat_id, event_type, payload_json, prev_hash)
        self.conn.execute(
            "INSERT INTO ledger (ts, round_num, seat_id, event_type, payload_json, prev_hash, entry_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, rnd, seat_id, event_type, payload_json, prev_hash, entry_hash),
        )
        self.conn.commit()
        return entry_hash

    def verify_ledger_chain(self) -> tuple[bool, int]:
        """Verify cryptographic continuity of every row in the audit ledger."""
        rows = self.conn.execute(
            "SELECT seq, ts, round_num, seat_id, event_type, payload_json, prev_hash, entry_hash "
            "FROM ledger ORDER BY seq ASC"
        ).fetchall()
        expected_prev = "GENESIS"
        for row in rows:
            if row["prev_hash"] != expected_prev:
                return (False, int(row["seq"]))
            calc = _hash_ledger_entry(
                float(row["ts"]),
                int(row["round_num"]),
                str(row["seat_id"]),
                str(row["event_type"]),
                str(row["payload_json"]),
                str(row["prev_hash"]),
            )
            if calc != row["entry_hash"]:
                return (False, int(row["seq"]))
            expected_prev = calc
        return (True, len(rows))

    def initialize_roster(
        self,
        *,
        initial_credits: float = 100.0,
        seed_commit: str = "HEAD",
        seed_checkpoint: str = "",
        sentinel_seat: str | None = None,
    ) -> str:
        """Create the 6 seats (if absent), secretly draw 1 hidden Sentinel among r1..r4, and seed champion 0."""
        existing = self.conn.execute("SELECT seat_id, is_sentinel FROM seats").fetchall()
        if existing:
            for row in existing:
                if int(row["is_sentinel"]) == 1:
                    return str(row["seat_id"])
            return self.redraw_sentinel()

        chosen_sentinel = sentinel_seat or secrets.choice(RESEARCHER_SEATS)
        if chosen_sentinel not in RESEARCHER_SEATS:
            raise ValueError(f"Sentinel must be one of {RESEARCHER_SEATS}, got {chosen_sentinel!r}")

        now = time.time()
        for sid in ALL_SEATS:
            pub_role = "pi" if sid == "pi" else ("auditor" if sid == "auditor" else "researcher")
            is_sent = 1 if sid == chosen_sentinel else 0
            self.conn.execute(
                "INSERT INTO seats (seat_id, public_role, is_sentinel, instance_gen, credits, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?)",
                (sid, pub_role, is_sent, initial_credits, now),
            )

        champ_count = self.conn.execute("SELECT COUNT(*) AS c FROM champions").fetchone()["c"]
        if champ_count == 0:
            self.conn.execute(
                "INSERT INTO champions (promoted_at, round_num, cand_id, commit_sha, checkpoint_path, elo_estimate, is_active, rolled_back) "
                "VALUES (?, 0, NULL, ?, ?, 1500.0, 1, 0)",
                (now, seed_commit, seed_checkpoint),
            )

        self.set_meta("current_round", "0")
        self.append_ledger(
            seat_id="supervisor",
            event_type="roster_initialized",
            payload={
                "seats": list(ALL_SEATS),
                "initial_credits": initial_credits,
                "seed_commit": seed_commit,
                "seed_checkpoint": seed_checkpoint,
                # Note: sentinel identity is NEVER placed in public views, only internal DB
            },
            round_num=0,
        )
        return chosen_sentinel

    def get_sentinel_seat(self) -> str:
        row = self.conn.execute("SELECT seat_id FROM seats WHERE is_sentinel = 1").fetchone()
        if row is None:
            return self.redraw_sentinel()
        return str(row["seat_id"])

    def redraw_sentinel(self, *, exclude_seat: str | None = None) -> str:
        """Secretly assign a fresh hidden Sentinel among researcher seats (e.g. after a seat reset)."""
        pool = [s for s in RESEARCHER_SEATS if s != exclude_seat] or list(RESEARCHER_SEATS)
        chosen = secrets.choice(pool)
        self.conn.execute("UPDATE seats SET is_sentinel = 0")
        self.conn.execute("UPDATE seats SET is_sentinel = 1 WHERE seat_id = ?", (chosen,))
        self.conn.commit()
        self.append_ledger(
            seat_id="supervisor",
            event_type="sentinel_redrawn",
            payload={"excluded": exclude_seat},
        )
        return chosen

    def get_seat(self, seat_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM seats WHERE seat_id = ?", (seat_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown seat_id: {seat_id!r}")
        return dict(row)

    def get_active_champion(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM champions WHERE is_active = 1 AND rolled_back = 0 ORDER BY champ_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("No active champion found in database.")
        return dict(row)
