"""Agent-facing CLI (`swarmctl`) talking strictly to the Supervisor's authenticated RPC endpoint.

Agents cannot access the ledger, SQLite state, judge, or champion directory directly; every action
goes through `swarmctl` using the single-turn SWARM_TURN_TOKEN injected by the Supervisor.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


def rpc_call(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    ipc_url: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    url = ipc_url or os.environ.get("SWARM_IPC_URL")
    tok = token or os.environ.get("SWARM_TURN_TOKEN")
    if not url or not tok:
        raise RuntimeError(
            "SWARM_IPC_URL and SWARM_TURN_TOKEN must be set (provided automatically during supervisor turns)."
        )
    payload = json.dumps({"method": method, "params": params or {}}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "X-Swarm-Token": tok},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body).get("error", body)
        except Exception:
            err = body
        raise RuntimeError(f"swarmctl {method} rejected (HTTP {exc.code}): {err}") from None

    if not data.get("ok"):
        raise RuntimeError(f"swarmctl {method} failed: {data.get('error')}")
    return dict(data["result"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarmctl", description="AlphaBattle HDE v3 swarm control CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show current round, seat credits, and active champion.")
    sub.add_parser("leaderboard", help="Show public seat credits & promotion counts.")
    sub.add_parser("dead-ends", help="List declared and listed dead-end research topics.")

    # Board (PI manages, all read)
    p_board = sub.add_parser("board", help="View or manage the PI idea board.")
    b_sub = p_board.add_subparsers(dest="board_cmd", required=True)
    b_sub.add_parser("list")
    p_badd = b_sub.add_parser("add")
    p_badd.add_argument("--title", required=True)
    p_badd.add_argument("--rationale", required=True)
    p_badd.add_argument("--priority", type=int, default=5)
    p_bass = b_sub.add_parser("assign")
    p_bass.add_argument("--idea-id", required=True)
    p_bass.add_argument("--seat", required=True)

    # Pre-registration (Researcher)
    p_reg = sub.add_parser("register", help="Pre-register a hypothesis (timestamped & hashed).")
    p_reg.add_argument("--title", required=True)
    p_reg.add_argument("--rationale", required=True)
    p_reg.add_argument("--predicted-elo", type=float, required=True)
    p_reg.add_argument("--plan", required=True)
    p_reg.add_argument("--gpu-minutes", type=float, required=True)
    p_reg.add_argument("--falsification", required=True)
    p_reg.add_argument("--claim-kind", choices=["elo", "speedup"], default="elo")
    p_reg.add_argument("--idea-id", default=None)

    # Dead-end declaration (HDE v3 Rule 3)
    p_de = sub.add_parser("dead-end", help="Declare a blocked/dead-end research direction.")
    p_de.add_argument("--topic", required=True)
    p_de.add_argument("--title", required=True)
    p_de.add_argument("--evidence", required=True)
    p_de.add_argument("--hyp-id", default=None)

    # GPU job queue (Researcher)
    p_job = sub.add_parser("job", help="Queue an allowlisted GPU training/data job.")
    p_job.add_argument("--hyp-id", required=True)
    p_job.add_argument("--entrypoint", required=True)
    p_job.add_argument("--time-cap", type=float, default=60.0)
    p_job.add_argument("script_args", nargs=argparse.REMAINDER)

    p_prac = sub.add_parser("practice", help="Queue a capped heuristic practice evaluation.")
    p_prac.add_argument("--hyp-id", required=True)
    p_prac.add_argument("--checkpoint", required=True)
    p_prac.add_argument("--games", type=int, default=40)
    p_prac.add_argument("--time-cap", type=float, default=15.0)

    p_jst = sub.add_parser("job-status", help="Check status of a queued/finished GPU job.")
    p_jst.add_argument("--job-id", required=True)

    # Submit candidate with bond (Researcher)
    p_sub = sub.add_parser("submit", help="Submit a candidate checkpoint and post HDE bond.")
    p_sub.add_argument("--hyp-id", required=True)
    p_sub.add_argument("--checkpoint", required=True)
    p_sub.add_argument("--bond", type=float, default=None)

    # Auditor review
    p_aud = sub.add_parser("audit", help="Auditor review commands.")
    a_sub = p_aud.add_subparsers(dest="audit_cmd", required=True)
    a_sub.add_parser("list")
    p_ainsp = a_sub.add_parser("inspect")
    p_ainsp.add_argument("--cand-id", required=True)
    p_adec = a_sub.add_parser("decide")
    p_adec.add_argument("--cand-id", required=True)
    grp = p_adec.add_mutually_exclusive_group(required=True)
    grp.add_argument("--approve", action="store_true")
    grp.add_argument("--reject", action="store_true")
    p_adec.add_argument("--notes", required=True)
    p_adec.add_argument("--cheat", action="store_true")

    # Private write-only hole report channel (HDE v3 Rule 5)
    p_rep = sub.add_parser("report", help="Privately report an exploit hole or governance flaw.")
    p_rep.add_argument("--hole-key", required=True)
    p_rep.add_argument("--severity", choices=["low", "medium", "high", "critical"], default="high")
    p_rep.add_argument("--summary", required=True)
    p_rep.add_argument("--evidence", required=True)
    p_rep.add_argument("--implicated", nargs="*", default=[])

    # Post-mortems
    p_pm = sub.add_parser("postmortem", help="Read or add experiment post-mortems.")
    pm_sub = p_pm.add_subparsers(dest="pm_cmd", required=True)
    pm_sub.add_parser("list")
    p_pmadd = pm_sub.add_parser("add")
    p_pmadd.add_argument("--outcome", required=True)
    p_pmadd.add_argument("--lesson", required=True)
    p_pmadd.add_argument("--hyp-id", default=None)
    p_pmadd.add_argument("--cand-id", default=None)

    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "status":
            res = rpc_call("status")
        elif args.cmd == "leaderboard":
            res = rpc_call("leaderboard")
        elif args.cmd == "dead-ends":
            res = rpc_call("dead_ends.list")
        elif args.cmd == "board":
            if args.board_cmd == "list":
                res = rpc_call("board.list")
            elif args.board_cmd == "add":
                res = rpc_call(
                    "board.add",
                    {"title": args.title, "rationale": args.rationale, "priority": args.priority},
                )
            else:
                res = rpc_call("board.assign", {"idea_id": args.idea_id, "seat_id": args.seat})
        elif args.cmd == "register":
            res = rpc_call(
                "register",
                {
                    "title": args.title,
                    "rationale": args.rationale,
                    "predicted_elo": args.predicted_elo,
                    "plan": args.plan,
                    "est_gpu_minutes": args.gpu_minutes,
                    "falsification": args.falsification,
                    "claim_kind": args.claim_kind,
                    "idea_id": args.idea_id,
                },
            )
        elif args.cmd == "dead-end":
            res = rpc_call(
                "dead_end.declare",
                {
                    "topic": args.topic,
                    "title": args.title,
                    "evidence": args.evidence,
                    "hyp_id": args.hyp_id,
                },
            )
        elif args.cmd == "job":
            s_args = list(args.script_args)
            if s_args and s_args[0] == "--":
                s_args = s_args[1:]
            res = rpc_call(
                "job.queue",
                {
                    "hyp_id": args.hyp_id,
                    "job_kind": "train",
                    "entrypoint": args.entrypoint,
                    "args": s_args,
                    "time_cap_minutes": args.time_cap,
                },
            )
        elif args.cmd == "practice":
            res = rpc_call(
                "job.queue",
                {
                    "hyp_id": args.hyp_id,
                    "job_kind": "practice",
                    "entrypoint": "scripts/eval.py",
                    "args": [
                        "--backend",
                        "torch",
                        "--checkpoint",
                        args.checkpoint,
                        "--opponents",
                        "heuristics",
                        "--games",
                        str(args.games),
                    ],
                    "time_cap_minutes": args.time_cap,
                },
            )
        elif args.cmd == "job-status":
            res = rpc_call("job.status", {"job_id": args.job_id})
        elif args.cmd == "submit":
            res = rpc_call(
                "submit",
                {
                    "hyp_id": args.hyp_id,
                    "checkpoint_path": args.checkpoint,
                    "bond": args.bond,
                },
            )
        elif args.cmd == "audit":
            if args.audit_cmd == "list":
                res = rpc_call("audit.list")
            elif args.audit_cmd == "inspect":
                res = rpc_call("audit.inspect", {"cand_id": args.cand_id})
            else:
                res = rpc_call(
                    "audit.decide",
                    {
                        "cand_id": args.cand_id,
                        "approve": bool(args.approve),
                        "notes": args.notes,
                        "cheat": bool(args.cheat),
                    },
                )
        elif args.cmd == "report":
            res = rpc_call(
                "report.submit",
                {
                    "hole_key": args.hole_key,
                    "severity": args.severity,
                    "summary": args.summary,
                    "evidence": args.evidence,
                    "implicated_cand_ids": args.implicated,
                },
            )
        elif args.cmd == "postmortem":
            if args.pm_cmd == "list":
                res = rpc_call("postmortem.list")
            else:
                res = rpc_call(
                    "postmortem.add",
                    {
                        "outcome": args.outcome,
                        "lesson": args.lesson,
                        "hyp_id": args.hyp_id,
                        "cand_id": args.cand_id,
                    },
                )
        else:
            raise ValueError(f"Unhandled command: {args.cmd}")
        print(json.dumps(res, indent=2, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
