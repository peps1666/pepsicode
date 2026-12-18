from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

from pepsicode.worktree.changes import has_unpushed_commits, has_worktree_changes
from pepsicode.worktree.manager import WorktreeManager

log = logging.getLogger(__name__)
EPHEMERAL_PATTERNS = [
    re.compile(r"^agent-a[0-9a-f]{7}$"),
    re.compile(r"^wf-[a-zA-Z0-9._-]{1,55}$"),
    re.compile(r"^exp-[0-9a-f]{8}$"),
]


def _is_ephemeral(name: str) -> bool:
    return any(p.match(name) for p in EPHEMERAL_PATTERNS)


def cleanup_stale_worktrees(manager: WorktreeManager, cutoff_hours: int = 24) -> int:
    worktree_dir = Path(manager.worktree_dir)
    if not worktree_dir.exists():
        return 0
    cutoff, removed = datetime.now() - timedelta(hours=cutoff_hours), 0
    for entry in worktree_dir.iterdir():
        name = entry.name
        if not entry.is_dir() or not _is_ephemeral(name):
            continue
        if manager.current_session and manager.current_session.worktree_name == name:
            continue
        try:
            if datetime.fromtimestamp(entry.stat().st_mtime) > cutoff:
                continue
        except OSError:
            continue
        entry_str = str(entry)
        head_sha = WorktreeManager.read_worktree_head_sha(entry_str)
        if head_sha is None or has_worktree_changes(entry_str, head_sha) or has_unpushed_commits(entry_str):
            continue
        try:
            result = manager._run_git(["worktree", "remove", "--force", entry_str])
            if result.returncode == 0:
                manager._run_git(["branch", "-D", f"worktree-{name}"])
                removed += 1
                log.info("Cleaned up stale worktree: %s", name)
            else:
                log.warning("Failed to remove stale worktree %s: %s", name, result.stderr.strip())
        except Exception as e:
            log.warning("Failed to clean up stale worktree %s: %s", name, e)
    return removed
