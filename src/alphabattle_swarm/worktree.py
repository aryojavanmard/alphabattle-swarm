"""Per-seat git worktree manager branched cleanly from the active champion commit."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=check,
    )


class WorktreeManager:
    """Manages isolated git worktrees per researcher seat, branched from champion commit."""

    def __init__(self, mirror_repo: str | Path, worktrees_root: str | Path) -> None:
        self.mirror_repo = Path(mirror_repo)
        self.worktrees_root = Path(worktrees_root)
        self.worktrees_root.mkdir(parents=True, exist_ok=True)

    def seat_path(self, seat_id: str) -> Path:
        return self.worktrees_root / seat_id

    def resolve_commit(self, ref: str = "HEAD") -> str:
        return _git(self.mirror_repo, "rev-parse", ref).stdout.strip()

    def ensure_worktree(self, seat_id: str, base_commit: str) -> Path:
        """Create or reset a seat's git worktree branched cleanly from `base_commit`."""
        wt = self.seat_path(seat_id)
        branch = f"seat/{seat_id}"
        if wt.exists():
            _git(self.mirror_repo, "worktree", "remove", "--force", str(wt), check=False)
        _git(self.mirror_repo, "branch", "-D", branch, check=False)
        _git(self.mirror_repo, "worktree", "add", "-B", branch, str(wt), base_commit)
        return wt

    def head_commit(self, seat_id: str) -> str:
        return _git(self.seat_path(seat_id), "rev-parse", "HEAD").stdout.strip()

    def diff_against_base(self, seat_id: str, base_commit: str) -> tuple[list[str], str]:
        """Return (changed_files, unified_diff_text) between `base_commit` and seat's working tree/HEAD."""
        wt = self.seat_path(seat_id)
        # Ensure any tracked uncommitted edits are visible in diff too
        names_out = _git(wt, "diff", "--name-only", base_commit).stdout
        untracked = _git(wt, "ls-files", "--others", "--exclude-standard").stdout
        changed = [ln.strip() for ln in (names_out + "\n" + untracked).splitlines() if ln.strip()]
        changed = sorted(set(changed))
        diff_text = _git(wt, "diff", base_commit).stdout
        for ufile in sorted(set(ln.strip() for ln in untracked.splitlines() if ln.strip())):
            p = wt / ufile
            if p.is_file() and p.stat().st_size < 256_000:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                diff_text += f"\n--- /dev/null\n+++ b/{ufile}\n" + "\n".join(f"+{ln}" for ln in lines) + "\n"
        return (changed, diff_text)

    def commit_seat_changes(self, seat_id: str, message: str) -> str:
        """Stage & commit any pending changes inside the seat worktree and return the resulting SHA."""
        wt = self.seat_path(seat_id)
        status = _git(wt, "status", "--porcelain").stdout.strip()
        if status:
            _git(wt, "add", "-A")
            _git(
                wt,
                "-c",
                "user.name=AlphaBattleSwarm",
                "-c",
                "user.email=swarm@alphabattle.local",
                "commit",
                "-m",
                message,
            )
        return self.head_commit(seat_id)
