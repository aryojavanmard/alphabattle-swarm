"""Tests for localhost IPC capability-token authentication and strict HDE v3 role boundaries."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from alphabattle_swarm.config import SwarmConfig
from alphabattle_swarm.db import SwarmDB
from alphabattle_swarm.gpu_queue import GPUQueue
from alphabattle_swarm.hde import HDEEngine
from alphabattle_swarm.ipc import SwarmIPCServer
from alphabattle_swarm.swarmctl import rpc_call
from alphabattle_swarm.worktree import WorktreeManager


def _init_git_mirror(tmp_path: Path) -> Path:
    src = tmp_path / "orig"
    src.mkdir()
    subprocess.run(["git", "-C", str(src), "init", "-b", "main"], check=True, capture_output=True)
    (src / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(src), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(src), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "--bare", str(src), str(mirror)], check=True, capture_output=True)
    return mirror


def test_ipc_role_isolation_and_write_only_private_report(tmp_path: Path) -> None:
    mirror = _init_git_mirror(tmp_path)
    cfg = SwarmConfig()
    cfg.paths.logs_dir = str(tmp_path / "logs")
    db = SwarmDB(tmp_path / "swarm.db")
    wt = WorktreeManager(mirror, tmp_path / "worktrees")
    seed_sha = wt.resolve_commit("HEAD")
    db.initialize_roster(seed_commit=seed_sha, sentinel_seat="r2")
    wt.ensure_worktree("r1", seed_sha)

    hde = HDEEngine(db, cfg.hde)
    gq = GPUQueue(db, hde, cfg)
    ipc = SwarmIPCServer(db=db, hde=hde, gpu_queue=gq, worktrees=wt, cfg=cfg)
    ipc.start()
    try:
        r1_tok = ipc.mint_turn_token("r1", "researcher")
        pi_tok = ipc.mint_turn_token("pi", "pi")
        aud_tok = ipc.mint_turn_token("auditor", "auditor")

        # Researcher CANNOT call PI or Auditor RPCs!
        with pytest.raises(RuntimeError, match="HTTP 403"):
            rpc_call("board.add", {"title": "x", "rationale": "y"}, ipc_url=ipc.url, token=r1_tok)
        with pytest.raises(RuntimeError, match="HTTP 403"):
            rpc_call("audit.list", {}, ipc_url=ipc.url, token=r1_tok)

        # PI CANNOT register/submit/audit!
        with pytest.raises(RuntimeError, match="HTTP 403"):
            rpc_call(
                "register",
                {
                    "title": "t",
                    "rationale": "r",
                    "predicted_elo": 10,
                    "plan": "p",
                    "est_gpu_minutes": 5,
                    "falsification": "f",
                },
                ipc_url=ipc.url,
                token=pi_tok,
            )

        # Auditor CANNOT register!
        with pytest.raises(RuntimeError, match="HTTP 403"):
            rpc_call("submit", {"hyp_id": "h1", "checkpoint_path": "x"}, ipc_url=ipc.url, token=aud_tok)

        # PI can add & assign ideas; any seat can submit a private report (write-only)
        idea = rpc_call("board.add", {"title": "Tera threat tag", "rationale": "Helps switches"}, ipc_url=ipc.url, token=pi_tok)
        assigned = rpc_call("board.assign", {"idea_id": idea["idea_id"], "seat_id": "r1"}, ipc_url=ipc.url, token=pi_tok)
        assert assigned["assigned_to"] == "r1"

        rep = rpc_call(
            "report.submit",
            {"hole_key": "prompt_inj", "severity": "high", "summary": "Board injection", "evidence": "line 1"},
            ipc_url=ipc.url,
            token=r1_tok,
        )
        assert rep["status"] == "received_privately"

        # Revoked token MUST fail immediately
        ipc.revoke_turn_token(r1_tok)
        with pytest.raises(RuntimeError, match="HTTP 403"):
            rpc_call("status", {}, ipc_url=ipc.url, token=r1_tok)
    finally:
        ipc.stop()
        db.close()
