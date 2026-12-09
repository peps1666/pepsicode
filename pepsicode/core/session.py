"""Session persistence and resume module.

Provides session data structures, autosave mechanism, and resume capabilities
to allow pepsicode to save and restore conversation state across restarts.
"""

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

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SESSIONS_DIR = PEPSI_CODE_DIR / "sessions"
AUTOSAVE_INTERVAL_SECONDS = 30  # Minimum seconds between autosaves
_STORE_LOCK = threading.RLock()
_INDEX_CACHE: tuple[Path, Path, tuple[int, int], dict[str, SessionMetadata]] | None = None


def _read_git_head(checkout: Path) -> str | None:
    return read_git_head(checkout)


def _atomic_write(path: Path, content: str) -> tuple[int, int]:
    atomic_write_text(path, content, fsync=True)
    return _index_signature(path.stat())


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class SessionMetadata:
    """Lightweight metadata for session listing."""

    session_id: str
    created_at: float  # Unix timestamp
    updated_at: float  # Unix timestamp
    first_message: str = ""  # Truncated first user message
    last_message: str = ""  # Truncated last message
    message_count: int = 0
    workspace: str = ""  # Working directory when session started
    has_visible_content: bool | None = None  # None for older indexes


@dataclass
class SessionData:
    """Complete session state that can be persisted and restored."""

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
        def read_archive():
            raw = _session_file(self.session_id).read_text(encoding="utf-8")
            return json.loads(raw)["agent_traces"]["records"]

        self.agent_traces = TraceManager(self.session_id, read_archive=read_archive)
        if self.metadata is None:
            self.metadata = SessionMetadata(
                session_id=self.session_id,
                created_at=self.created_at,
                updated_at=self.updated_at,
                message_count=len(self.messages),
                workspace=self.workspace,
            )

    def update_metadata(self) -> None:
        """Refresh metadata from current state."""
        self.updated_at = time.time()
        self.metadata.updated_at = self.updated_at
        self.metadata.message_count = len(self.messages)
        self.metadata.has_visible_content = _has_recoverable_content(self, include_service=False)

        # Extract first user message (truncated)
        self.metadata.first_message = ""
        for msg in self.messages:
            if msg.get("role") == "user" and not msg.get("internal"):
                content = msg.get("displayContent", msg.get("content", ""))
                self.metadata.first_message = content[:100]
                break

        # Extract last message (truncated)
        self.metadata.last_message = ""
        for msg in reversed(self.messages):
            if msg.get("role") in ("user", "assistant") and not msg.get("internal"):
                content = msg.get("content", "")
                self.metadata.last_message = content[:100]
                break


# ---------------------------------------------------------------------------
# Session file operations
# ---------------------------------------------------------------------------


def _session_file(session_id: str) -> Path:
    """Return path to a session JSON file."""
    return SESSIONS_DIR / f"{session_id}.json"


def _session_index_file() -> Path:
    """Return path to the session index file."""
    return PEPSI_CODE_DIR / "sessions_index.json"


def resolve_session_id(session_id: str) -> str | None:
    """Resolve a full session id from an exact id or a unique prefix."""
    candidate = session_id.strip()
    if not candidate:
        return None

    if _session_file(candidate).exists():
        return candidate

    matches = [sid for sid in _load_session_index() if sid.startswith(candidate)]
    if not matches:
        matches = [path.stem for path in SESSIONS_DIR.glob(f"{candidate}*.json") if path.is_file()]
    return matches[0] if len(matches) == 1 else None


def _load_session_index() -> dict[str, SessionMetadata]:
    """Load the session index (lightweight metadata for all sessions)."""
    global _INDEX_CACHE
    index_path = _session_index_file()
    with _STORE_LOCK:
        try:
            signature = _index_signature(index_path.stat())
            key = (index_path, SESSIONS_DIR, signature)
            if _INDEX_CACHE is not None and _INDEX_CACHE[:3] == key:
                return _INDEX_CACHE[3].copy()
            with index_path.open(encoding="utf-8") as stream:
                signature = _index_signature(os.fstat(stream.fileno()))
                data = json.load(stream)
            if not isinstance(data, dict):
                raise TypeError("Session index must be an object")
            index = {sid: SessionMetadata(**meta) for sid, meta in data.items()}
            _INDEX_CACHE = (index_path, SESSIONS_DIR, signature, index)
            return index.copy()
        except (FileNotFoundError, ValueError, TypeError):
            _INDEX_CACHE = None
            return {}


def _index_signature(info: os.stat_result) -> tuple[int, int]:
    return info.st_mtime_ns, info.st_size


@contextmanager
def _lock_session_index():
    """Serialize index read/modify/write across local session processes."""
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
        # Closing the handle releases the OS lock on both platforms.
        yield


def _save_session_index(index: dict[str, SessionMetadata]) -> None:
    """Save the session index."""
    global _INDEX_CACHE
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    index_path = _session_index_file()
    serializable = {sid: vars(meta) for sid, meta in index.items()}
    signature = _atomic_write(index_path, json.dumps(serializable, separators=(",", ":")) + "\n")
    _INDEX_CACHE = (index_path, SESSIONS_DIR, signature, index)


def save_session(session: SessionData) -> None:
    """Persist a complete session to disk."""
    with session._tree_lock, _STORE_LOCK:
        # Existing sessions are never removed or suppressed: a selected
        # historical branch may be empty while other branches remain useful.
        if not _session_file(session.session_id).exists() and not _has_recoverable_content(session):
            return
        _save_session_locked(session)


def _save_session_locked(session: SessionData) -> None:
    from pepsicode.core.session_tree import record_messages

    record_messages(session, session.messages)
    session.update_metadata()
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

    # Save full session data
    session_path = _session_file(session.session_id)
    traces_payload = session.agent_traces.serialize()
    serializable = serialize_session(session, traces_payload)
    _atomic_write(session_path, json.dumps(serializable, separators=(",", ":"), ensure_ascii=False) + "\n")
    session.agent_traces.set_persistence_error(None)
    session.agent_traces.retain_recent(traces_payload["records"])

    # The session file is the authoritative commit. An auxiliary index failure
    # must not report rejection after input has already been durably accepted.
    try:
        with _lock_session_index():
            index = _load_session_index()
            previous = index.get(session.session_id)
            # Background saves still refresh the authoritative timestamp.
            if previous is None or replace(previous, updated_at=session.updated_at) != session.metadata:
                index[session.session_id] = replace(session.metadata)
                _save_session_index(index)
    except OSError as error:
        logger.warning("Session committed but its listing index could not be updated: %s", error)


def load_session(session_id: str) -> SessionData | None:
    """Load a session from disk by full id or unique prefix. Returns None if not found."""
    resolved_id = resolve_session_id(session_id)
    if resolved_id is None:
        return None

    session_path = _session_file(resolved_id)
    if not session_path.exists():
        return None

    try:
        raw = session_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return recover_session(data, head_reader=_read_git_head)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def normalize_workspace(workspace: str) -> str:
    """Return a stable workspace identity for path comparisons.

    Session metadata keeps the original path for display.  Comparisons use a
    resolved, platform-normalized path so trailing separators, relative paths,
    and Windows path casing do not split one workspace into multiple groups.
    """
    if not workspace:
        return ""
    return os.path.normcase(str(Path(workspace).expanduser().resolve(strict=False)))


def same_workspace(left: str, right: str) -> bool:
    """Return whether two workspace paths identify the same directory."""
    return bool(left and right) and normalize_workspace(left) == normalize_workspace(right)


def list_sessions(workspace: str | None = None) -> list[SessionMetadata]:
    """List available sessions, optionally scoped to one workspace."""
    index = _load_session_index()
    sessions = [replace(meta) for sid, meta in index.items() if _session_file(sid).exists()]
    if workspace is not None:
        sessions = [meta for meta in sessions if same_workspace(meta.workspace, workspace)]
    visible = []
    for meta in sessions:
        if meta.has_visible_content is True:
            visible.append(meta)
            continue
        # Old indexes do not tell us whether an apparently empty session has
        # pending work or archived branches. Inspect it; never delete it.
        session = load_session(meta.session_id)
        if session is None or _has_recoverable_content(session, include_service=False):
            visible.append(meta)
    sessions = visible
    sessions.sort(key=lambda s: s.updated_at, reverse=True)
    return sessions


def delete_session(session_id: str) -> bool:
    """Delete a session from disk. Returns True if deleted."""
    session_path = _session_file(session_id)
    if not session_path.exists():
        return False

    try:
        with _STORE_LOCK, _lock_session_index():
            session_path.unlink()
            index = _load_session_index()
            if index.pop(session_id, None) is not None:
                _save_session_index(index)
        return True
    except OSError:
        return False


def cleanup_old_sessions(max_sessions: int = 50) -> int:
    """Remove oldest sessions beyond max_sessions limit. Returns count deleted."""
    sessions = list_sessions()
    if len(sessions) <= max_sessions:
        return 0

    to_delete = sessions[max_sessions:]
    deleted = 0
    for meta in to_delete:
        if delete_session(meta.session_id):
            deleted += 1
    return deleted


# ---------------------------------------------------------------------------
# Session creation helpers
# ---------------------------------------------------------------------------


def create_new_session(workspace: str) -> SessionData:
    """Create a new empty session."""
    from pepsicode.workspace_permissions import get_workspace_default

    now = time.time()
    session_id = uuid.uuid4().hex[:12]
    mode = get_workspace_default(workspace)
    return SessionData(
        session_id=session_id,
        created_at=now,
        updated_at=now,
        workspace=workspace,
        access_mode=mode,
        permission_mode=mode,
    )


def get_latest_session(workspace: str | None = None) -> SessionData | None:
    """Get the most recent session, optionally filtered by workspace."""
    sessions = list_sessions(workspace=workspace)
    return load_session(sessions[0].session_id) if sessions else None


# ---------------------------------------------------------------------------
# Autosave manager
# ---------------------------------------------------------------------------


class AutosaveManager:
    """Manages automatic session saving with rate limiting."""

    def __init__(self, session: SessionData, interval: int = AUTOSAVE_INTERVAL_SECONDS):
        self.session = session
        self.interval = interval
        self._last_save_time = time.time()  # Initialize to current time
        self._dirty = False

    def mark_dirty(self) -> None:
        """Mark session as needing save."""
        self._dirty = True

    def should_save(self) -> bool:
        """Check if autosave should trigger."""
        if not self._dirty:
            return False
        elapsed = time.time() - self._last_save_time
        return elapsed >= self.interval

    def save_if_needed(self) -> bool:
        """Save if dirty and interval elapsed. Returns True if saved."""
        if self.should_save():
            save_session(self.session)
            self._last_save_time = time.time()
            self._dirty = False
            return True
        return False

    def force_save(self) -> None:
        """Force immediate save regardless of interval."""
        save_session(self.session)
        self._last_save_time = time.time()
        self._dirty = False


# ---------------------------------------------------------------------------
# Session formatting for display
# ---------------------------------------------------------------------------


def format_session_list(sessions: list[SessionMetadata]) -> str:
    """Format sessions as a human-readable list."""
    if not sessions:
        return "No saved sessions found."

    lines = ["Saved sessions:", ""]
    for i, meta in enumerate(sessions, 1):
        created = time.strftime(
            "%Y-%m-%d %H:%M",
            time.localtime(meta.created_at),
        )
        workspace = meta.workspace or "unknown"
        first_msg = meta.first_message or "(empty)"
        count = meta.message_count

        lines.append(f"  {i}. [{meta.session_id[:8]}] {created} - {workspace}")
        lines.append(f"     Messages: {count} | First: {first_msg}")
        lines.append("")

    lines.append(f"Total: {len(sessions)} session(s)")
    return "\n".join(lines)


def format_session_resume(session: SessionData) -> str:
    """Format session info for resume confirmation."""
    created = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(session.created_at),
    )
    updated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(session.updated_at),
    )
    return (
        f"Resuming session {session.session_id[:8]}\n"
        f"  Created: {created}\n"
        f"  Updated: {updated}\n"
        f"  Messages: {len(session.messages)}\n"
        f"  Workspace: {session.workspace}"
    )
