"""Session persistence and resume module."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from pepsicode.agents.trace import TraceManager
from pepsicode.atomic_io import atomic_write_text
from pepsicode.config import PEPSI_CODE_DIR
from pepsicode.core.git_meta import _GIT_SHA as _GIT_SHA
from pepsicode.core.git_meta import read_git_head
from pepsicode.core.session_recovery import _has_recoverable_content, recover_session, serialize_session
from pepsicode.logging_config import get_logger

logger = get_logger("session")
SESSIONS_DIR = PEPSI_CODE_DIR / "sessions"
AUTOSAVE_INTERVAL_SECONDS = 30
_STORE_LOCK = threading.RLock()
_INDEX_CACHE: tuple[Path, Path, tuple[int, int], dict[str, SessionMetadata]] | None = None


def _read_git_head(checkout: Path) -> str | None:
    return read_git_head(checkout)


def _index_signature(info: os.stat_result) -> tuple[int, int]:
    return info.st_mtime_ns, info.st_size


def _atomic_write(path: Path, content: str) -> tuple[int, int]:
    atomic_write_text(path, content, fsync=True)
    return _index_signature(path.stat())


@dataclass
class SessionMetadata:
    session_id: str
    created_at: float
    updated_at: float
    first_message: str = ""
    last_message: str = ""
    message_count: int = 0
    workspace: str = ""
    has_visible_content: bool | None = None


@dataclass
class SessionData:
    session_id: str
    created_at: float
    updated_at: float
    workspace: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    transcript_entries: list[dict[str, Any]] = field(default_factory=list)
    history: list[str] = field(default_factory=list)
    permissions_summary: dict[str, Any] | list[str] = field(default_factory=dict)
    skills: list[dict[str, Any]] = field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    permission_mode: str = "default"
    access_mode: str = "auto"
    profile: str = "default"
    plan_file_path: str | None = None
    model_settings: dict[str, str] = field(default_factory=dict)
    verification_state: dict[str, Any] | None = None
    execution_state: dict[str, Any] | None = None
    task_control: dict[str, Any] = field(default_factory=dict)
    loaded_tools: list[str] | None = None
    tree: dict[str, Any] = field(default_factory=dict)
    parent_session_id: str | None = None
    parent_entry_id: str | None = None
    _default_plan_start: bool = field(default=False, repr=False, compare=False)
    _tree_lock: Any = field(default_factory=threading.RLock, repr=False, compare=False)
    metadata: SessionMetadata = field(default=cast(SessionMetadata, None))
    agent_traces: TraceManager = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        self.agent_traces = TraceManager(
            self.session_id,
            read_archive=lambda: json.loads(_session_file(self.session_id).read_text(encoding="utf-8"))["agent_traces"][
                "records"
            ],
        )
        if self.metadata is None:
            self.metadata = SessionMetadata(
                self.session_id,
                self.created_at,
                self.updated_at,
                message_count=len(self.messages),
                workspace=self.workspace,
            )

    def update_metadata(self) -> None:
        self.updated_at = self.metadata.updated_at = time.time()
        self.metadata.message_count = len(self.messages)
        self.metadata.has_visible_content = _has_recoverable_content(self, include_service=False)
        self.metadata.first_message = next(
            (
                m.get("displayContent", m.get("content", ""))[:100]
                for m in self.messages
                if m.get("role") == "user" and not m.get("internal")
            ),
            "",
        )
        self.metadata.last_message = next(
            (
                m.get("content", "")[:100]
                for m in reversed(self.messages)
                if m.get("role") in ("user", "assistant") and not m.get("internal")
            ),
            "",
        )


def _session_file(session_id: str) -> Path:
    return SESSIONS_DIR / f"{session_id}.json"


def _session_index_file() -> Path:
    return PEPSI_CODE_DIR / "sessions_index.json"


def resolve_session_id(session_id: str) -> str | None:
    if not (cand := session_id.strip()):
        return None
    if _session_file(cand).exists():
        return cand
    matches = [sid for sid in _load_session_index() if sid.startswith(cand)] or [
        p.stem for p in SESSIONS_DIR.glob(f"{cand}*.json") if p.is_file()
    ]
    return matches[0] if len(matches) == 1 else None


def _load_session_index() -> dict[str, SessionMetadata]:
    global _INDEX_CACHE
    index_path = _session_index_file()
    with _STORE_LOCK:
        try:
            key = (index_path, SESSIONS_DIR, _index_signature(index_path.stat()))
            if _INDEX_CACHE is not None and _INDEX_CACHE[:3] == key:
                return _INDEX_CACHE[3].copy()
            with index_path.open(encoding="utf-8") as stream:
                sig, data = _index_signature(os.fstat(stream.fileno())), json.load(stream)
            if not isinstance(data, dict):
                raise TypeError("Session index must be an object")
            index = {sid: SessionMetadata(**meta) for sid, meta in data.items()}
            _INDEX_CACHE = (index_path, SESSIONS_DIR, sig, index)
            return index.copy()
        except (FileNotFoundError, ValueError, TypeError):
            _INDEX_CACHE = None
            return {}


@contextmanager
def _lock_session_index():
    index_path = _session_index_file()
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with index_path.with_suffix(".lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield


def _save_session_index(index: dict[str, SessionMetadata]) -> None:
    global _INDEX_CACHE
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    index_path = _session_index_file()
    sig = _atomic_write(
        index_path, json.dumps({sid: vars(m) for sid, m in index.items()}, separators=(",", ":")) + "\n"
    )
    _INDEX_CACHE = (index_path, SESSIONS_DIR, sig, index)


def save_session(session: SessionData) -> None:
    with session._tree_lock, _STORE_LOCK:
        if not _session_file(session.session_id).exists() and not _has_recoverable_content(session):
            return
        _save_session_locked(session)


def _save_session_locked(session: SessionData) -> None:
    from pepsicode.core.session_tree import record_messages

    record_messages(session, session.messages)
    session.update_metadata()
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    traces = session.agent_traces.serialize()
    _atomic_write(
        _session_file(session.session_id),
        json.dumps(serialize_session(session, traces), separators=(",", ":"), ensure_ascii=False) + "\n",
    )
    session.agent_traces.set_persistence_error(None)
    session.agent_traces.retain_recent(traces["records"])
    try:
        with _lock_session_index():
            index = _load_session_index()
            prev = index.get(session.session_id)
            if prev is None or replace(prev, updated_at=session.updated_at) != session.metadata:
                index[session.session_id] = replace(session.metadata)
                _save_session_index(index)
    except OSError as error:
        logger.warning("Session committed but its listing index could not be updated: %s", error)


def load_session(session_id: str) -> SessionData | None:
    if (resolved := resolve_session_id(session_id)) is None or not (path := _session_file(resolved)).exists():
        return None
    try:
        return recover_session(json.loads(path.read_text(encoding="utf-8")), head_reader=_read_git_head)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def normalize_workspace(workspace: str) -> str:
    return os.path.normcase(str(Path(workspace).expanduser().resolve(strict=False))) if workspace else ""


def same_workspace(left: str, right: str) -> bool:
    return bool(left and right) and normalize_workspace(left) == normalize_workspace(right)


def list_sessions(workspace: str | None = None) -> list[SessionMetadata]:
    sessions = [replace(m) for sid, m in _load_session_index().items() if _session_file(sid).exists()]
    if workspace is not None:
        sessions = [m for m in sessions if same_workspace(m.workspace, workspace)]
    visible = [
        m
        for m in sessions
        if m.has_visible_content is True
        or (s := load_session(m.session_id)) is None
        or _has_recoverable_content(s, include_service=False)
    ]
    visible.sort(key=lambda s: s.updated_at, reverse=True)
    return visible


def delete_session(session_id: str) -> bool:
    path = _session_file(session_id)
    if not path.exists():
        return False
    try:
        with _STORE_LOCK, _lock_session_index():
            path.unlink()
            index = _load_session_index()
            if index.pop(session_id, None) is not None:
                _save_session_index(index)
        return True
    except OSError:
        return False


def cleanup_old_sessions(max_sessions: int = 50) -> int:
    return sum(delete_session(m.session_id) for m in list_sessions()[max_sessions:])


def create_new_session(workspace: str) -> SessionData:
    from pepsicode.workspace_permissions import get_workspace_default

    now, mode = time.time(), get_workspace_default(workspace)
    return SessionData(uuid.uuid4().hex[:12], now, now, workspace, access_mode=mode, permission_mode=mode)


def get_latest_session(workspace: str | None = None) -> SessionData | None:
    sessions = list_sessions(workspace=workspace)
    return load_session(sessions[0].session_id) if sessions else None


class AutosaveManager:
    def __init__(self, session: SessionData, interval: int = AUTOSAVE_INTERVAL_SECONDS):
        self.session, self.interval, self._last_save_time, self._dirty = session, interval, time.time(), False

    def mark_dirty(self) -> None:
        self._dirty = True

    def should_save(self) -> bool:
        return self._dirty and time.time() - self._last_save_time >= self.interval

    def save_if_needed(self) -> bool:
        if self.should_save():
            self.force_save()
            return True
        return False

    def force_save(self) -> None:
        save_session(self.session)
        self._last_save_time, self._dirty = time.time(), False


def format_session_list(sessions: list[SessionMetadata]) -> str:
    if not sessions:
        return "No saved sessions found."
    lines = ["Saved sessions:", ""]
    for i, m in enumerate(sessions, 1):
        created = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.created_at))
        lines.extend(
            [
                f"  {i}. [{m.session_id[:8]}] {created} - {m.workspace or 'unknown'}",
                f"     Messages: {m.message_count} | First: {m.first_message or '(empty)'}",
                "",
            ]
        )
    lines.append(f"Total: {len(sessions)} session(s)")
    return "\n".join(lines)


def format_session_resume(session: SessionData) -> str:
    created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(session.created_at))
    updated = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(session.updated_at))
    return (
        f"Resuming session {session.session_id[:8]}\n  Created: {created}\n"
        f"  Updated: {updated}\n  Messages: {len(session.messages)}\n  Workspace: {session.workspace}"
    )
