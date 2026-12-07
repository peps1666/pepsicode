"""Session persistence and resume module.

Provides session data structures, autosave mechanism, and resume capabilities
to allow pepsicode to save and restore conversation state across restarts.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, cast

from pepsicode.agents.trace import TraceManager
from pepsicode.config import PEPSI_CODE_DIR
from pepsicode.logging_config import get_logger

logger = get_logger("session")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SESSIONS_DIR = PEPSI_CODE_DIR / "sessions"
AUTOSAVE_INTERVAL_SECONDS = 30  # Minimum seconds between autosaves
_STORE_LOCK = threading.RLock()
_INDEX_CACHE: tuple[Path, Path, tuple[int, int], dict[str, SessionMetadata]] | None = None
_GIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _read_git_head(checkout: Path) -> str | None:
    """Read the Git HEAD commit SHA of ``checkout`` without spawning a subprocess."""
    dot_git = checkout / ".git"
    try:
        if dot_git.is_file():
            marker = dot_git.read_text(encoding="utf-8").strip()
            if not marker.startswith("gitdir:"):
                return None
            raw_dir = marker[len("gitdir:") :].strip()
            git_dir = Path(raw_dir)
            if not git_dir.is_absolute():
                git_dir = (checkout / git_dir).resolve()
        elif dot_git.is_dir():
            git_dir = dot_git
        else:
            return None
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            common_dir = (git_dir / commondir_file.read_text(encoding="utf-8").strip()).resolve()
        else:
            common_dir = git_dir
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if _GIT_SHA.fullmatch(head_text):
            return head_text
        if not head_text.startswith("ref:"):
            return None
        ref_name = head_text[len("ref:") :].strip()
        for base in (git_dir, common_dir):
            ref_path = base / ref_name
            if ref_path.is_file():
                sha = ref_path.read_text(encoding="utf-8").strip()
                return sha if _GIT_SHA.fullmatch(sha) else None
        packed = common_dir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref_name:
                    sha = parts[0].strip()
                    return sha if _GIT_SHA.fullmatch(sha) else None
    except OSError:
        return None
    return None


def _atomic_write(path: Path, content: str) -> tuple[int, int]:
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        signature = _index_signature(temporary.stat())
        os.replace(temporary, path)
        return signature
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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


def _has_recoverable_content(session: SessionData, *, include_service: bool = True) -> bool:
    """Do not create blank sessions, but keep unfinished work and archived branches."""

    def conversation_message(message: Any) -> bool:
        if not isinstance(message, dict) or message.get("internal") or message.get("role") not in {"user", "assistant"}:
            return False
        content = message.get("displayContent", message.get("content"))
        return bool(content.strip()) if isinstance(content, str) else bool(content)

    if any(conversation_message(message) for message in session.messages):
        return True
    if any(
        conversation_message(node.get("message")) for node in session.tree.get("nodes", []) if isinstance(node, dict)
    ):
        return True
    if any(
        entry.get("kind") == "user" and str(entry.get("body", "")).strip()
        for entry in session.transcript_entries
        if isinstance(entry, dict)
    ):
        return True
    # The QQ bridge stores the session ID immediately after creation and must
    # be able to resume it after a restart even before the first message.
    if (
        session.execution_state
        or session.agent_traces.has_records()
        or (session.plan_file_path and (not session._default_plan_start or Path(session.plan_file_path).is_file()))
        or (include_service and session.profile != "default")
    ):
        return True
    if session.verification_state and (
        session.verification_state.get("pending") or session.verification_state.get("last_report")
    ):
        return True

    def populated(value: Any) -> bool:
        if isinstance(value, dict):
            return any(populated(item) for key, item in value.items() if key != "version")
        if isinstance(value, (list, tuple)):
            return any(populated(item) for item in value)
        return bool(value)

    return populated(session.task_control)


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
    serializable = {
        "session_id": session.session_id,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "workspace": session.workspace,
        "messages": session.messages,
        "transcript_entries": session.transcript_entries,
        "history": session.history,
        "permissions_summary": session.permissions_summary,
        "skills": session.skills,
        "mcp_servers": session.mcp_servers,
        "permission_mode": session.permission_mode,
        "access_mode": session.access_mode,
        "profile": session.profile,
        "plan_file_path": session.plan_file_path,
        "model_settings": session.model_settings,
        "verification_state": session.verification_state,
        "execution_state": session.execution_state,
        "task_control": session.task_control,
        "agent_traces": traces_payload,
        "loaded_tools": session.loaded_tools,
        "tree": session.tree,
        "parent_session_id": session.parent_session_id,
        "parent_entry_id": session.parent_entry_id,
        "metadata": {
            "session_id": session.metadata.session_id,
            "created_at": session.metadata.created_at,
            "updated_at": session.metadata.updated_at,
            "first_message": session.metadata.first_message,
            "last_message": session.metadata.last_message,
            "message_count": session.metadata.message_count,
            "workspace": session.metadata.workspace,
            "has_visible_content": session.metadata.has_visible_content,
        },
    }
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
        metadata = SessionMetadata(**data.get("metadata", {}))
        from pepsicode.core.session_tree import validate_tree
        from pepsicode.core.task_control import validate_control

        validate_tree(data.get("tree", {}))
        validate_control(data.get("task_control", {}))
        control = data.get("task_control", {})
        task = control.get("task")
        if task:
            from pepsicode.core.file_contract import migrate_file_contract
            from pepsicode.orchestration.reporting import restore_worker_output

            migrate_file_contract(task)
            restore_worker_output(control)
        current_proof = False
        if task and task.get("status") == "complete":
            proof = task.get("acceptance") or {}
        else:
            proof = {}
        if proof.get("kind") == "worker_reports":
            from pepsicode.orchestration.reporting import worker_report_only, worker_results

            workers = worker_results(control, task)
            current_proof = bool(
                proof.get("valid")
                and proof.get("task_revision") == task["revision"]
                and worker_report_only(task)
                and bool(workers)
                and workers == proof.get("workers")
                and all(w["state"] == "result_ready" for w in workers)
            )
        elif task and task.get("status") == "complete":
            from pepsicode.core.workspace_state import digest, task_paths, workspace_state

            # Acceptance rooted at a delivered integration froze the digest of
            # that checkout, so the proof is rechecked against the delivered
            # version. If the checkout is gone the recorded digest can no
            # longer be reproduced and the main workspace comparison fails
            # conservatively.
            delivered = proof.get("delivered") or {}
            proof_workspace = data["workspace"]
            delivered_ok = True
            if delivered:
                checkout_path = delivered.get("checkout")
                expected_sha = delivered.get("head_sha")
                if (
                    not isinstance(checkout_path, str)
                    or not checkout_path
                    or not Path(checkout_path).is_dir()
                    or not isinstance(expected_sha, str)
                    or not _GIT_SHA.fullmatch(expected_sha)
                ):
                    delivered_ok = False
                else:
                    proof_workspace = checkout_path
                    delivered_ok = _read_git_head(Path(checkout_path)) == expected_sha
            try:
                current_proof = bool(
                    delivered_ok
                    and proof.get("valid")
                    and proof.get("task_revision") == task["revision"]
                    and proof.get("criteria_digest") == digest(task["criteria"])
                    and proof.get("workspace", {}).get("digest")
                    == workspace_state(proof_workspace, include_paths=task_paths(task))["digest"]
                )
            except (OSError, ValueError):
                current_proof = False
        if task and task.get("status") == "complete" and not current_proof:
            # Retain archived evidence verbatim; it has no proof for the current workspace.
            task["legacy_evidence"] = task.get("evidence", [])
            task.update(status="incomplete", evidence=[], assurance="needs_recheck")
        session = SessionData(
            session_id=data["session_id"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            workspace=data["workspace"],
            messages=data.get("messages", []),
            transcript_entries=data.get("transcript_entries", []),
            history=data.get("history", []),
            permissions_summary=data.get("permissions_summary", {}),
            skills=data.get("skills", []),
            mcp_servers=data.get("mcp_servers", []),
            permission_mode=data.get("permission_mode", "default"),
            access_mode={
                "trust_commands": "auto",
                "default": "ask",
            }.get(data.get("access_mode", "auto"), data.get("access_mode", "auto")),
            profile=data.get("profile", "default"),
            plan_file_path=data.get("plan_file_path"),
            model_settings=data.get("model_settings", {}),
            verification_state=data.get("verification_state"),
            execution_state=data.get("execution_state"),
            task_control=control,
            loaded_tools=data.get("loaded_tools")
            if isinstance(data.get("loaded_tools"), list) and all(isinstance(x, str) for x in data["loaded_tools"])
            else None,
            tree=data.get("tree", {}),
            parent_session_id=data.get("parent_session_id"),
            parent_entry_id=data.get("parent_entry_id"),
            metadata=metadata,
        )
        session.agent_traces.restore(data.get("agent_traces", {}))
        if session.agent_traces.has_records() and session.execution_state:
            from pepsicode.execution.runtime import recover_execution_calls

            unresolved = recover_execution_calls(session.workspace, session.execution_state)
            session.execution_state["unknown_trace_ids"] = sorted(
                {item["trace_id"] for item in unresolved if item.get("trace_id")}
            )
        return session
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
