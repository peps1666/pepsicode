from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass

from pepsicode.execution import process as process_service

log = logging.getLogger(__name__)
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}


def _run_git(args: list[str], cwd: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    from pepsicode.subprocess_utils import hide_window_kwargs

    return process_service.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        **hide_window_kwargs(),
        env={**os.environ, **GIT_ENV},
    )


@dataclass
class Changes:
    uncommitted: int = 0
    new_commits: int = 0


def count_worktree_changes(wt_path: str, head_commit: str) -> Changes:
    changes = Changes()
    try:
        status = _run_git(["status", "--porcelain"], cwd=wt_path)
        if status.returncode == 0:
            changes.uncommitted = sum(1 for line in status.stdout.splitlines() if line.strip())
    except (subprocess.SubprocessError, OSError):
        changes.uncommitted = 1
    if not head_commit:
        return changes
    try:
        rev_list = _run_git(["rev-list", "--count", f"{head_commit}..HEAD"], cwd=wt_path)
        if rev_list.returncode == 0:
            changes.new_commits = int(rev_list.stdout.strip() or 0)
    except (subprocess.SubprocessError, OSError, ValueError):
        changes.new_commits = 1
    return changes


def has_worktree_changes(wt_path: str, head_commit: str) -> bool:
    c = count_worktree_changes(wt_path, head_commit)
    return c.uncommitted > 0 or c.new_commits > 0


def has_unpushed_commits(wt_path: str) -> bool:
    try:
        remote = _run_git(["remote"], cwd=wt_path)
        if remote.returncode != 0 or not remote.stdout.strip():
            return False
        res = _run_git(["rev-list", "--max-count=1", "HEAD", "--not", "--remotes"], cwd=wt_path)
        return bool(res.stdout.strip()) if res.returncode == 0 else True
    except (subprocess.SubprocessError, OSError):
        return True
