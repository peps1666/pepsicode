"""Read repository and linked worktree HEAD metadata."""

from __future__ import annotations

import re
from pathlib import Path

_GIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def read_git_head(path: str | Path, *, worktree_only: bool = False) -> str | None:
    """Read HEAD without spawning Git.

    The worktree manager checks linked checkouts only and historically leaves
    validation of the ref value to its callers. Session proofs require a SHA.
    """
    checkout = Path(path)
    dot_git = checkout / ".git"
    has_metadata = Path.exists if worktree_only else Path.is_file
    try:
        if has_metadata(dot_git):
            marker = dot_git.read_text(encoding="utf-8").strip()
            if not marker.startswith("gitdir:"):
                return None
            raw_dir = marker[len("gitdir:") :].strip()
            git_dir = Path(raw_dir)
            if not git_dir.is_absolute():
                git_dir = (checkout / git_dir).resolve()
        elif not worktree_only and dot_git.is_dir():
            git_dir = dot_git
        else:
            return None
        commondir_file = git_dir / "commondir"
        if has_metadata(commondir_file):
            common_dir = (git_dir / commondir_file.read_text(encoding="utf-8").strip()).resolve()
        else:
            common_dir = git_dir
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if _GIT_SHA.fullmatch(head_text):
            return head_text
        if not head_text.startswith("ref:"):
            return head_text if worktree_only else None
        ref_name = head_text[len("ref:") :].strip()
        for base in (git_dir, common_dir):
            ref_path = base / ref_name
            if has_metadata(ref_path):
                sha = ref_path.read_text(encoding="utf-8").strip()
                return sha if worktree_only or _GIT_SHA.fullmatch(sha) else None
        packed = common_dir / "packed-refs"
        if has_metadata(packed):
            for line in packed.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#") or (not worktree_only and line.startswith("^")):
                    continue
                parts = line.split() if worktree_only else line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref_name:
                    sha = parts[0].strip()
                    return sha if worktree_only or _GIT_SHA.fullmatch(sha) else None
    except OSError:
        return None
    return None
