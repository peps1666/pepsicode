"""Read repository and linked worktree HEAD metadata."""

from __future__ import annotations

import re
from pathlib import Path

_GIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def read_git_head(path: str | Path, *, worktree_only: bool = False) -> str | None:
    checkout = Path(path)
    dot_git = checkout / ".git"
    has_meta = Path.exists if worktree_only else Path.is_file
    try:
        if has_meta(dot_git):
            marker = dot_git.read_text(encoding="utf-8").strip()
            if not marker.startswith("gitdir:"):
                return None
            git_dir = Path(marker[7:].strip())
            if not git_dir.is_absolute():
                git_dir = (checkout / git_dir).resolve()
        elif not worktree_only and dot_git.is_dir():
            git_dir = dot_git
        else:
            return None
        cdir_file = git_dir / "commondir"
        common_dir = (
            (git_dir / cdir_file.read_text(encoding="utf-8").strip()).resolve() if has_meta(cdir_file) else git_dir
        )
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if _GIT_SHA.fullmatch(head_text):
            return head_text
        if not head_text.startswith("ref:"):
            return head_text if worktree_only else None
        ref_name = head_text[4:].strip()
        for base in (git_dir, common_dir):
            ref_path = base / ref_name
            if has_meta(ref_path):
                sha = ref_path.read_text(encoding="utf-8").strip()
                return sha if worktree_only or _GIT_SHA.fullmatch(sha) else None
        packed = common_dir / "packed-refs"
        if has_meta(packed):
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
