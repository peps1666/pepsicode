from __future__ import annotations

import json
import logging
from dataclasses import asdict
from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.worktree.models import WorktreeSession

log = logging.getLogger(__name__)
SESSION_FILENAME = "worktree-session.json"


def _session_path(pepsi_dir: Path) -> Path:
    return pepsi_dir / SESSION_FILENAME


def save_worktree_session(pepsi_dir: Path, session: WorktreeSession | None) -> None:
    path = _session_path(pepsi_dir)
    payload = "{}" if session is None else json.dumps(asdict(session), indent=2)
    FILES.write_text(FILES.context(path), path, payload)


def load_worktree_session(pepsi_dir: Path) -> WorktreeSession | None:
    path = _session_path(pepsi_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not data or "worktree_path" not in data:
            return None
        return WorktreeSession(
            original_cwd=data["original_cwd"],
            worktree_path=data["worktree_path"],
            worktree_name=data["worktree_name"],
            original_branch=data["original_branch"],
            original_head_commit=data["original_head_commit"],
            session_id=data.get("session_id", ""),
        )
    except (json.JSONDecodeError, KeyError) as e:
        log.warning("Failed to load worktree session: %s", e)
        return None
