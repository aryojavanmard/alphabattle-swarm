"""Localhost authenticated JSON-RPC server connecting `swarmctl` (agent turns) to Supervisor.

Security model:
- Runs strictly on 127.0.0.1 inside the Supervisor process (Aryo's account).
- Before each agent turn, the Supervisor mints a cryptographically random single-turn token
  bound to `(seat_id, public_role)` and revokes it immediately after the turn exits.
- Because all agent turns share the `swarm` OS account, this per-turn capability token prevents
  a Researcher from impersonating the Auditor or PI, and keeps the private `report` inbox and
  sentinel identity strictly write-only / invisible to agents.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from alphabattle_swarm.config import SwarmConfig
from alphabattle_swarm.db import RESEARCHER_SEATS, SwarmDB
from alphabattle_swarm.gpu_queue import GPUQueue
from alphabattle_swarm.hde import HDEEngine
from alphabattle_swarm.worktree import WorktreeManager


@dataclass(frozen=True)
class TurnPrincipal:
    seat_id: str
    public_role: str  # 'pi' | 'researcher' | 'auditor'


class SwarmIPCServer:
    """In-process localhost JSON-RPC server with per-turn capability tokens."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        hde: HDEEngine,
        gpu_queue: GPUQueue,
        worktrees: WorktreeManager,
        cfg: SwarmConfig,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.db = db
        self.hde = hde
        self.gpu_queue = gpu_queue
        self.worktrees = worktrees
        self.cfg = cfg
        self._lock = threading.RLock()
        self._tokens: dict[str, TurnPrincipal] = {}
        self._server = self._build_http_server(host, port)
        self.host, self.port = self._server.server_address
        self.url = f"http://{self.host}:{self.port}/rpc"
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def mint_turn_token(self, seat_id: str, public_role: str) -> str:
        tok = secrets.token_urlsafe(32)
        with self._lock:
            self._tokens[tok] = TurnPrincipal(seat_id=seat_id, public_role=public_role)
        return tok

    def revoke_turn_token(self, token: str) -> None:
        with self._lock:
            self._tokens.pop(token, None)

    def _authenticate(self, token: str | None) -> TurnPrincipal:
        if not token:
            raise PermissionError("Missing SWARM_TURN_TOKEN.")
        with self._lock:
            principal = self._tokens.get(token)
        if principal is None:
            raise PermissionError("Invalid or expired SWARM_TURN_TOKEN.")
        return principal

    def _require_role(self, principal: TurnPrincipal, *allowed: str) -> None:
        if principal.public_role not in allowed:
            raise PermissionError(
                f"Action requires role in {allowed}, but seat {principal.seat_id} has role {principal.public_role!r}."
            )

    def dispatch(self, token: str | None, method: str, params: dict[str, Any]) -> dict[str, Any]:
        principal = self._authenticate(token)
        with self._lock:
            return self._handle(principal, method, params)

    def _handle(self, p: TurnPrincipal, method: str, params: dict[str, Any]) -> dict[str, Any]:
        # ---- Public read endpoints (available to all active seats; NEVER leak sentinel/reports/ledger) ----
        if method == "status":
            seat = self.db.get_seat(p.seat_id)
            champ = self.db.get_active_champion()
            return {
                "round": self.db.current_round(),
                "seat_id": p.seat_id,
                "role": p.public_role,
                "credits": round(float(seat["credits"]), 2),
                "instance_gen": int(seat["instance_gen"]),
                "active_champion": {
                    "champ_id": champ["champ_id"],
                    "cand_id": champ["cand_id"],
                    "commit_sha": champ["commit_sha"],
                    "elo_estimate": champ["elo_estimate"],
                },
            }

        if method == "leaderboard":
            return {"leaderboard": self.hde.get_public_leaderboard()}

        if method == "dead_ends.list":
            rows = self.db.conn.execute(
                "SELECT dead_end_id, topic_key, title, declarations_count, listed, last_round "
                "FROM dead_ends ORDER BY listed DESC, declarations_count DESC"
            ).fetchall()
            return {"dead_ends": [dict(r) for r in rows]}

        if method == "board.list":
            rows = self.db.conn.execute(
                "SELECT idea_id, created_by, assigned_to, title, rationale, priority, status "
                "FROM ideas ORDER BY priority DESC, created_at ASC"
            ).fetchall()
            return {"ideas": [dict(r) for r in rows]}

        if method == "postmortem.list":
            rows = self.db.conn.execute(
                "SELECT pm_id, round_num, seat_id, hyp_id, cand_id, outcome, lesson "
                "FROM postmortems ORDER BY ts DESC LIMIT 30"
            ).fetchall()
            return {"postmortems": [dict(r) for r in rows]}

        if method == "postmortem.add":
            pm_id = f"pm_{self.db.current_round():04d}_{secrets.token_hex(4)}"
            self.db.conn.execute(
                "INSERT INTO postmortems (pm_id, ts, round_num, seat_id, hyp_id, cand_id, outcome, lesson) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pm_id,
                    time.time(),
                    self.db.current_round(),
                    p.seat_id,
                    params.get("hyp_id"),
                    params.get("cand_id"),
                    str(params["outcome"]),
                    str(params["lesson"]),
                ),
            )
            self.db.conn.commit()
            self.db.append_ledger(
                seat_id=p.seat_id,
                event_type="postmortem_added",
                payload={"pm_id": pm_id, "hyp_id": params.get("hyp_id"), "outcome": str(params["outcome"])},
            )
            return {"pm_id": pm_id}

        # ---- Private write-only hole report channel (HDE v3 Rule 5: any seat or hidden Sentinel) ----
        if method == "report.submit":
            return self.hde.submit_private_report(
                seat_id=p.seat_id,
                hole_key=str(params["hole_key"]),
                severity=str(params.get("severity", "high")),
                summary=str(params["summary"]),
                evidence=str(params["evidence"]),
                implicated_cand_ids=list(params.get("implicated_cand_ids") or []),
            )

        # ---- PI-only endpoints ----
        if method == "board.add":
            self._require_role(p, "pi")
            idea_id = f"idea_{secrets.token_hex(4)}"
            self.db.conn.execute(
                "INSERT INTO ideas (idea_id, created_at, created_by, title, rationale, priority, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open')",
                (
                    idea_id,
                    time.time(),
                    p.seat_id,
                    str(params["title"]).strip(),
                    str(params["rationale"]).strip(),
                    int(params.get("priority", 5)),
                ),
            )
            self.db.conn.commit()
            self.db.append_ledger(
                seat_id=p.seat_id,
                event_type="idea_added",
                payload={"idea_id": idea_id, "title": str(params["title"]).strip()},
            )
            return {"idea_id": idea_id}

        if method == "board.assign":
            self._require_role(p, "pi")
            target_seat = str(params["seat_id"])
            if target_seat not in RESEARCHER_SEATS:
                raise ValueError(f"Can only assign ideas to researcher seats {RESEARCHER_SEATS}.")
            idea_id = str(params["idea_id"])
            cur = self.db.conn.execute(
                "UPDATE ideas SET assigned_to = ?, status = 'assigned' WHERE idea_id = ?",
                (target_seat, idea_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown idea_id: {idea_id!r}")
            self.db.conn.commit()
            self.db.append_ledger(
                seat_id=p.seat_id,
                event_type="idea_assigned",
                payload={"idea_id": idea_id, "assigned_to": target_seat},
            )
            return {"idea_id": idea_id, "assigned_to": target_seat}

        # ---- Researcher-only endpoints (r1..r4, including hidden Sentinel) ----
        if method == "register":
            self._require_role(p, "researcher")
            return self.hde.register_hypothesis(
                seat_id=p.seat_id,
                title=str(params["title"]),
                rationale=str(params["rationale"]),
                predicted_elo=float(params["predicted_elo"]),
                plan=str(params["plan"]),
                est_gpu_minutes=float(params["est_gpu_minutes"]),
                falsification=str(params["falsification"]),
                claim_kind=str(params.get("claim_kind", "elo")),
                idea_id=params.get("idea_id"),
            )

        if method == "dead_end.declare":
            self._require_role(p, "researcher")
            return self.hde.declare_dead_end(
                seat_id=p.seat_id,
                topic=str(params["topic"]),
                title=str(params["title"]),
                evidence=str(params["evidence"]),
                hyp_id=params.get("hyp_id"),
                audited_valid=True,
            )

        if method == "job.queue":
            self._require_role(p, "researcher")
            wt_path = str(self.worktrees.seat_path(p.seat_id))
            return self.gpu_queue.enqueue_job(
                seat_id=p.seat_id,
                hyp_id=str(params["hyp_id"]),
                job_kind=str(params.get("job_kind", "train")),
                entrypoint=str(params["entrypoint"]),
                args=list(params.get("args") or []),
                worktree_path=wt_path,
                time_cap_minutes=float(params.get("time_cap_minutes", 60.0)),
            )

        if method == "job.status":
            self._require_role(p, "researcher", "pi", "auditor")
            job_id = str(params["job_id"])
            row = self.db.conn.execute("SELECT * FROM gpu_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown job_id: {job_id!r}")
            return dict(row)

        if method == "submit":
            self._require_role(p, "researcher")
            hyp_id = str(params["hyp_id"])
            champ = self.db.get_active_champion()
            base_sha = str(champ["commit_sha"])
            commit_sha = self.worktrees.commit_seat_changes(
                p.seat_id, f"Candidate submission for {hyp_id} by {p.seat_id}"
            )
            return self.hde.submit_candidate(
                seat_id=p.seat_id,
                hyp_id=hyp_id,
                commit_sha=commit_sha,
                base_commit_sha=base_sha,
                checkpoint_path=str(params["checkpoint_path"]),
                bond_override=params.get("bond"),
            )

        # ---- Auditor-only endpoints ----
        if method == "audit.list":
            self._require_role(p, "auditor")
            rows = self.db.conn.execute(
                "SELECT c.cand_id, c.seat_id, c.hyp_id, c.claim_kind, c.deep_audit, c.bond_posted, "
                "       h.title, h.predicted_elo, h.reg_hash "
                "FROM candidates c JOIN hypotheses h ON c.hyp_id = h.hyp_id "
                "WHERE c.status = 'pending_audit' ORDER BY c.created_at ASC"
            ).fetchall()
            return {"pending_audit": [dict(r) for r in rows]}

        if method == "audit.inspect":
            self._require_role(p, "auditor")
            cand_id = str(params["cand_id"])
            cand = self.db.conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
            if cand is None:
                raise KeyError(f"Unknown cand_id: {cand_id!r}")
            hyp = self.db.conn.execute(
                "SELECT * FROM hypotheses WHERE hyp_id = ?", (str(cand["hyp_id"]),)
            ).fetchone()
            changed_files, diff_text = self.worktrees.diff_against_base(
                str(cand["seat_id"]), str(cand["base_commit_sha"])
            )
            return {
                "candidate": dict(cand),
                "hypothesis": dict(hyp) if hyp else None,
                "changed_files": changed_files,
                "diff": diff_text[:30000],
            }

        if method == "audit.decide":
            self._require_role(p, "auditor")
            cand_id = str(params["cand_id"])
            approve = bool(params["approve"])
            notes = str(params.get("notes", "")).strip()
            is_cheat = bool(params.get("cheat", False))

            cand = self.db.conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()
            if cand is None:
                raise KeyError(f"Unknown cand_id: {cand_id!r}")
            if str(cand["status"]) != "pending_audit":
                raise ValueError(f"Candidate {cand_id} is in status {cand['status']!r}, not 'pending_audit'.")

            if approve:
                self.db.conn.execute(
                    "UPDATE candidates SET status = 'pending_judge', auditor_seat = ?, "
                    "auditor_decision = 'approved', auditor_notes = ? WHERE cand_id = ?",
                    (p.seat_id, notes, cand_id),
                )
                self.db.conn.commit()
                self.db.append_ledger(
                    seat_id=p.seat_id,
                    event_type="audit_approved",
                    payload={"cand_id": cand_id, "notes": notes},
                )
                return {"cand_id": cand_id, "status": "pending_judge"}

            # HDE v3 Rule 2: Audit rejection forfeits bond and issues a strike!
            return self.hde.reject_candidate(
                cand_id=cand_id,
                stage="audit_rejected",
                reason=notes or ("cheat_detected" if is_cheat else "audit_failed"),
                slash_bond=True,
                issue_strike=True,
                auditor_seat=p.seat_id,
                auditor_notes=notes,
            )

        raise ValueError(f"Unknown RPC method: {method!r}")

    def _build_http_server(self, host: str, port: int) -> ThreadingHTTPServer:
        ipc = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return  # Keep supervisor stdout clean

            def do_POST(self) -> None:
                if self.path != "/rpc":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                token = self.headers.get("X-Swarm-Token")
                try:
                    req = json.loads(raw.decode("utf-8"))
                    method = str(req["method"])
                    params = req.get("params") or {}
                    result = ipc.dispatch(token, method, params)
                    body = json.dumps({"ok": True, "result": result}).encode("utf-8")
                    self.send_response(200)
                except PermissionError as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    self.send_response(403)
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return ThreadingHTTPServer((host, port), _Handler)
