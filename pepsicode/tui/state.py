"""Terminal session state, transcript mutations and background persistence."""

from __future__ import annotations

import logging
import os
import threading
from bisect import bisect_right
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any

from pepsicode.context.history import load_history_entries
from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.session import (
    AutosaveManager,
    SessionData,
    SessionMetadata,
    create_new_session,
    format_session_list,
    format_session_resume,
    get_latest_session,
    list_sessions,
    load_session,
    same_workspace,
)
from pepsicode.core.session_tree import rebuild_transcript, record_messages
from pepsicode.core.state import AppState, Store, create_app_store
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.hooks import HookContext, HookEngine, HookEvent
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_settings import apply_model_settings, model_selection_error
from pepsicode.llm.providers import model_settings_snapshot
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.tui.command_picker import CommandPicker
from pepsicode.tui.idle_sharks import IdleSharks
from pepsicode.tui.provider_wizard import ProviderWizard
from pepsicode.tui.screen import FrameRenderer, Selection
from pepsicode.tui.settings_picker import SettingsPicker
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import ChatMessage, ModelAdapter


@dataclass
class TtyAppArgs:
    runtime: dict | None
    tools: ToolRegistry
    model: ModelAdapter
    messages: list[ChatMessage]
    cwd: str
    permissions: PermissionManager
    context_manager: Any | None = None
    # Shared cost tracker -- when provided by the caller the TTY app reuses it
    # so sub-agent token usage (recorded via the Task tool) is visible to the
    # session-level budget guard.  When ``None`` a fresh tracker is created.
    cost_tracker: CostTracker | None = None
    # Trace manager for sub-agent observability (token/tool-call tree).
    trace_manager: Any | None = None
    hook_engine: HookEngine | None = None
    memory: Any | None = None


def _emit_tty_hook(
    args: TtyAppArgs,
    event: HookEvent,
    *,
    data: dict[str, Any] | None = None,
) -> None:
    if args.hook_engine is None:
        return
    mode = getattr(args.permissions.mode, "value", str(args.permissions.mode))
    try:
        args.hook_engine.emit(
            event,
            HookContext(
                event=event,
                cwd=args.cwd,
                data=data or {},
                metadata={"permission_mode": mode, "agent_scope": "main"},
            ),
        )
    except Exception as error:  # noqa: BLE001 - UI hooks are isolated
        logging.debug("Hook event %s failed: %s", event.value, error)


def _drain_tty_hook_notifications(args: TtyAppArgs, state: ScreenState) -> None:
    from . import app

    if args.hook_engine is None:
        return
    for notification in args.hook_engine.drain_notifications():
        marker = "ok" if notification.success else "error"
        app._push_transcript_entry(
            state,
            kind="assistant",
            body=f"[hook:{notification.hook_id} {marker}] {notification.output}",
        )


@dataclass
class PendingApproval:
    request: dict[str, Any]
    resolve: Callable[[dict[str, Any]], None]
    details_expanded: bool = False
    details_scroll_offset: int = 0
    selected_choice_index: int = 0
    feedback_mode: bool = False
    feedback_input: str = ""


@dataclass
class AggregatedEditProgress:
    entry_id: int
    tool_name: str
    path: str
    total: int = 1
    completed: int = 0
    errors: int = 0
    last_output: str = ""


@dataclass
class _StreamLayout:
    """Index cached blocks without copying all of their lines into each frame."""

    blocks: list[list[str]] = field(default_factory=list)
    ends: list[int] = field(default_factory=list)
    headers: dict[int, int] = field(default_factory=dict)

    def __len__(self) -> int:
        return self.ends[-1] if self.ends else 0

    def __getitem__(self, index: int) -> str:
        if index < 0:
            index += len(self)
        if index < 0:
            raise IndexError(index)
        block_index = bisect_right(self.ends, index)
        start = self.ends[block_index - 1] if block_index else 0
        return self.blocks[block_index][index - start]


@dataclass
class ScreenState:
    latest_usage: dict | None = None
    usage_stats_key: tuple | None = None
    usage_stats: dict | None = None
    input: str = ""
    pending_images: list[dict[str, str]] = field(default_factory=list)
    cursor_offset: int = 0
    composer_scroll_row: int = 0
    composer_prompt_width: int = 0
    transcript: list[TranscriptEntry] = field(default_factory=list)
    entry_by_id: dict[int, TranscriptEntry] = field(default_factory=dict, init=False, repr=False)
    _indexed_transcript: list[TranscriptEntry] | None = field(default=None, init=False, repr=False)
    transcript_scroll_offset: int = 0
    transcript_total_lines: int = 0
    # Rows and width of the last rendered stream transcript viewport.
    transcript_view_height: int = 0
    transcript_layout_cols: int = 0
    user_scrolled_away: bool = False
    _animation_frame: int = 0
    _spinner_last_tick_at: float = 0.0
    selected_slash_index: int = 0
    status: str | None = None
    active_tool: str | None = None
    active_tool_count: int = 0
    recent_tools: list[dict[str, str]] = field(default_factory=list)
    history: list[str] = field(default_factory=list)
    history_index: int = 0
    history_draft: str = ""
    next_entry_id: int = 1
    pending_approval: PendingApproval | None = None
    resume_picker_sessions: list[SessionMetadata] | None = None
    resume_picker_index: int = 0
    settings_picker: SettingsPicker | None = None
    command_picker: CommandPicker | None = None
    provider_wizard: ProviderWizard | None = None
    is_busy: bool = False
    # Session persistence
    session: SessionData | None = None
    autosave: AutosaveManager | None = None
    io_worker: ThreadPoolExecutor | None = field(default=None, init=False, repr=False)
    io_wake: Callable[[], None] | None = field(default=None, init=False, repr=False)
    io_completions: SimpleQueue[Callable[[], None]] = field(default_factory=SimpleQueue, init=False, repr=False)
    autosave_pending: Future | None = field(default=None, init=False, repr=False)
    session_changed: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    # State management (Zustand-style)
    app_state: Store[AppState] | None = None
    # Cost tracking
    cost_tracker: CostTracker | None = None
    # Background agent thread
    agent_thread: Any = None
    agent_result: dict | None = None
    agent_lock: Any = None
    cancellation_event: threading.Event = field(default_factory=threading.Event, repr=False)
    input_queue: TurnInputQueue = field(default_factory=TurnInputQueue, repr=False)
    pending_inputs: list[dict] = field(default_factory=list)
    returned_inputs: list[str] = field(default_factory=list)
    # Tool execution timing tracker
    tool_start_time: float | None = None
    # Streaming state: the entry currently being streamed into (if any).
    streaming_entry_id: int | None = None
    stream_fragments: dict[int, list[str]] = field(default_factory=dict, init=False, repr=False)
    stream_lock: Any = field(default_factory=threading.RLock, init=False, repr=False)
    # The model's reasoning streams into its own entry, separate from answer text.
    thinking_entry_id: int | None = None
    frame_renderer: FrameRenderer = field(default_factory=FrameRenderer, repr=False)
    home_sharks: IdleSharks = field(default_factory=IdleSharks, repr=False)
    home_sharks_visible: bool = False
    home_foreground: tuple[list[str], int, int, set[int]] | None = field(default=None, init=False, repr=False)
    trace_cache_key: tuple | None = field(default=None, init=False, repr=False)
    trace_cache_view: dict | None = field(default=None, init=False, repr=False)
    trace_cache_summary: str | None = field(default=None, init=False, repr=False)
    trace_refresh_deferred: bool = field(default=False, init=False, repr=False)
    # Mouse text selection (drawn by frame_renderer.selection or row_highlights).
    selection_dragging: bool = False
    selection_notice: str | None = None
    transcript_top_row: int = 0
    transcript_content_cols: int = 0
    transcript_rendered_lines: list[str] | _StreamLayout = field(default_factory=list, repr=False)
    transcript_window_rows: list[int | None] = field(default_factory=list, repr=False)
    transcript_selection: Selection | None = None
    selection_drag_pos: tuple[int, int] | None = None
    selection_autoscroll_at: float = 0.0
    scrollbar_rect: tuple[int, int, int, int, int] | None = None
    scrollbar_dragging: bool = False
    scrollbar_drag_offset: int = 0
    exit_requested_at: float | None = None
    # Finished turns fold their tool/progress activity behind one header row.
    # Keys are the first entry id of each activity run.
    expanded_activity_groups: set[int] = field(default_factory=set)
    # Screen row -> activity group id for headers visible in the last frame.
    activity_header_rows: dict[int, int] = field(default_factory=dict)
    # Keep a toggled header on the row it was on: (group id, screen row).
    activity_anchor: tuple[int, int] | None = None
    agent_panel_offset: int = 0
    agent_panel_session: str | None = None
    agent_panel_live_ids: set[str] = field(default_factory=set)
    agent_panel_start_col: int | None = None
    agent_panel_actions: dict[int, tuple[str, Any]] = field(default_factory=dict)
    sidebar_mode: str = "auto"


def _stream_entry(state: ScreenState, entry_id: int) -> TranscriptEntry | None:
    _sync_transcript_index(state)
    return state.entry_by_id.get(entry_id)


def _sync_transcript_index(state: ScreenState) -> None:
    if state._indexed_transcript is not state.transcript or len(state.entry_by_id) != len(state.transcript):
        state.entry_by_id = {entry.id: entry for entry in state.transcript}
        state._indexed_transcript = state.transcript


def _merge_stream_fragments(state: ScreenState, entry_id: int) -> TranscriptEntry | None:
    """Merge one pending buffer while holding stream_lock."""
    fragments = state.stream_fragments.pop(entry_id, None)
    entry = _stream_entry(state, entry_id)
    if entry is not None and fragments:
        entry.body = "".join((entry.body, *fragments))
        state.session_changed.set()
    return entry


def _flush_stream_fragments(state: ScreenState) -> None:
    if not state.stream_fragments:
        return
    with state.stream_lock:
        for entry_id in tuple(state.stream_fragments):
            _merge_stream_fragments(state, entry_id)


def _snapshot_session(args: TtyAppArgs, state: ScreenState) -> None:
    """Copy live state before every save, including an in-progress transcript."""
    session = state.session
    if session is None:
        return
    if state.io_worker is None and state.autosave:
        state.session_changed.clear()
        state.autosave.mark_dirty()
    with session._tree_lock:
        if not state.is_busy:
            record_messages(session, args.messages)
        live = session.messages if state.is_busy and session.tree else args.messages
        messages = [dict(message) for message in live]
        with state.stream_lock:
            _flush_stream_fragments(state)
            transcript = [
                {
                    "id": entry.id,
                    "kind": entry.kind,
                    "toolName": entry.toolName,
                    "status": entry.status,
                    "body": entry.body,
                    "collapsed": entry.collapsed,
                    "collapsedSummary": entry.collapsedSummary,
                    "collapsePhase": entry.collapsePhase,
                    "toolSummary": entry.toolSummary,
                }
                for entry in state.transcript
            ]
        verification = snapshot_verification_state(args.tools, args.runtime)
        session.messages = messages
        session.verification_state = verification
        session.transcript_entries = transcript
        session.history = list(state.history)
        session.permissions_summary = args.permissions.get_summary()
        session.skills = args.tools.get_skills()
        session.mcp_servers = args.tools.get_mcp_servers()
        session.access_mode = args.permissions.access_mode.value
        session.permission_mode = args.permissions.mode.value
        session.plan_file_path = args.permissions.plan_file_path
        if args.runtime and not isinstance(args.model, MockModelAdapter):
            session.model_settings = model_settings_snapshot(args.runtime)


def _queue_ui_write(state: ScreenState, write: Callable, *args: Any) -> Future | None:
    if state.io_worker is None:
        write(*args)
        return None
    future = state.io_worker.submit(write, *args)

    def report_failure(result: Future) -> None:
        if error := result.exception():
            logging.error("TUI persistence failed: %s", error)

    future.add_done_callback(report_failure)
    return future


def _complete_input_write(state: ScreenState, write: Callable, complete: Callable[[Future], None]) -> None:
    """Publish a durable-input result on the UI thread after the write has settled."""
    if state.io_worker is None:
        result: Future = Future()
        try:
            result.set_result(write())
        except (ValueError, OSError) as error:
            result.set_exception(error)
        complete(result)
        return

    def notify(result: Future) -> None:
        state.io_completions.put(partial(complete, result))
        if state.io_wake is not None:
            state.io_wake()

    state.io_worker.submit(write).add_done_callback(notify)


def _drain_input_writes(state: ScreenState) -> bool:
    changed = False
    while True:
        try:
            complete = state.io_completions.get_nowait()
        except Empty:
            return changed
        complete()
        changed = True


def _autosave_if_due(args: TtyAppArgs, state: ScreenState) -> float | None:
    """Queue a dirty snapshot and return seconds until another check is needed."""
    from . import app

    autosave = state.autosave
    if autosave is None:
        return None
    if state.session_changed.is_set():
        # Clear before copying so updates arriving during the save can trigger
        # the next one, even though AutosaveManager clears its own dirty bit.
        state.session_changed.clear()
        autosave.mark_dirty()
    pending = state.autosave_pending
    if pending:
        if not pending.done():
            return None  # Its completion wakes the loop.
        state.autosave_pending = None
        if pending.exception():
            autosave.mark_dirty()
    if not autosave._dirty:
        return None
    remaining = autosave.interval - (app.time.time() - autosave._last_save_time)
    if remaining > 0:
        return remaining
    if state.io_worker is None:
        app._snapshot_session(args, state)
        autosave.save_if_needed()
        return None
    if not autosave.session._tree_lock.acquire(blocking=False):
        # A core checkpoint or an explicit save may be writing this session.
        return 0.016
    try:
        app._snapshot_session(args, state)
    finally:
        autosave.session._tree_lock.release()
    autosave._dirty = False
    autosave._last_save_time = app.time.time()
    state.autosave_pending = _queue_ui_write(state, app.save_session, autosave.session)
    return None


def _get_session_stats(args: TtyAppArgs, state: ScreenState) -> dict[str, int]:
    """Get current session statistics.

    Returns a dict with transcript, message, skill, and MCP server counts.
    """
    return {
        "transcriptCount": len(state.transcript),
        "messageCount": len(args.messages),
        "skillCount": len(args.tools.get_skills()),
        "mcpCount": len(args.tools.get_mcp_servers()),
    }


def _push_transcript_entry(state: ScreenState, **kwargs: Any) -> int:
    """Create and append a new transcript entry.

    Returns the unique entry ID for later updates.
    """
    with state.stream_lock:
        _sync_transcript_index(state)
        entry_id = state.next_entry_id
        state.next_entry_id += 1
        if kwargs.get("kind") == "tool":
            kwargs.setdefault("toolSummary", kwargs.get("body"))
        entry = TranscriptEntry(id=entry_id, **kwargs)
        state.entry_by_id[entry_id] = entry
        state.transcript.append(entry)
    state.session_changed.set()
    return entry_id


def _restore_transcript_entry(data: dict[str, Any]) -> TranscriptEntry:
    # Sessions saved while thumbnails were enabled may still contain this field.
    return TranscriptEntry(**{key: value for key, value in data.items() if key != "imagePreviews"})


def _restore_model_settings(args: TtyAppArgs, session: SessionData) -> None:
    if not session.model_settings or not args.runtime or isinstance(args.model, MockModelAdapter):
        return
    try:
        apply_model_settings(
            args.runtime,
            session.model_settings["model"],
            session.model_settings.get("reasoningEffort", "default"),
            context_manager=args.context_manager,
            provider=session.model_settings.get("provider"),
        )
    except (KeyError, ValueError) as error:
        # A removed provider profile must not make an old conversation impossible to open.
        logging.getLogger(__name__).warning("Could not restore session model settings: %s", error)


def _initialize_tty_session_permissions(permissions: PermissionManager, session: SessionData, *, fresh: bool) -> None:
    permissions.set_access_mode(session.access_mode)
    if fresh:
        session.plan_file_path = permissions.enter_plan_mode()
        session.permission_mode = permissions.mode.value
        session._default_plan_start = True
    else:
        permissions.restore_plan_state(session.permission_mode, session.plan_file_path)


def _restore_session_into_state(
    args: TtyAppArgs,
    state: ScreenState,
    session: SessionData,
) -> None:
    from . import app

    if not same_workspace(args.cwd, session.workspace):
        raise ValueError(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
    args.messages = list(session.messages)
    args.tools.restore_loaded_tools(session.loaded_tools)
    restore_verification_state(args.tools, args.runtime, session.verification_state, session.messages)
    state.latest_usage = None
    state.usage_stats_key = None
    if args.context_manager is not None:
        args.context_manager.select_branch(args.messages, args.cwd, args.permissions)
    args.permissions.mode = args.permissions.access_mode
    args.permissions.plan_file_path = None
    args.permissions.set_access_mode(session.access_mode)
    args.permissions.restore_plan_state(session.permission_mode, session.plan_file_path)
    _restore_model_settings(args, session)
    state.session = session
    state.autosave = AutosaveManager(session)
    state.session_changed.clear()
    if not session.transcript_entries and session.messages:
        rebuild_transcript(session)
    state.transcript = [app._restore_transcript_entry(entry) for entry in session.transcript_entries]
    _sync_transcript_index(state)
    state.next_entry_id = max((entry.id for entry in state.transcript), default=0) + 1
    state.expanded_activity_groups.clear()
    state.activity_anchor = None
    state.transcript_scroll_offset = 0
    state.transcript_total_lines = 0
    state.user_scrolled_away = False
    state.resume_picker_sessions = None
    state.resume_picker_index = 0
    state.input = ""
    state.cursor_offset = 0
    state.status = f"Resumed session {session.session_id[:8]}"
    if state.app_state:

        def update_app_state(app_state: AppState) -> AppState:
            app_state.session_id = session.session_id
            app_state.workspace = session.workspace
            app_state.message_count = len(session.messages)
            app_state.model = args.runtime.get("model", "unknown") if args.runtime else "unknown"
            app_state.update_timestamp()
            return app_state

        state.app_state.set_state(update_app_state)


def _mark_running_tools_as_error(state: ScreenState, message: str) -> None:
    """Mark all currently running tools as failed with the given error message.

    This is used when a turn ends unexpectedly while tools are still running.
    """
    with state.stream_lock:
        for entry in state.transcript:
            if entry.kind == "tool" and entry.status == "running":
                entry.status = "error"
                entry.body = message
                entry.collapsed = False
                entry.collapsedSummary = None
                entry.collapsePhase = None
                state.session_changed.set()
                state.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
        if any(e.kind == "tool" and e.status == "error" for e in state.transcript):
            state.active_tool = None


def _update_tool_entry(
    state: ScreenState,
    entry_id: int,
    status: str,
    body: str,
) -> None:
    """Update a tool entry's status and output body.

    Automatically un-collapses the entry so the new content is visible.
    """
    with state.stream_lock:
        entry = _stream_entry(state, entry_id)
        if entry is not None and entry.kind == "tool":
            entry.status = status
            entry.body = body
            entry.collapsed = False
            entry.collapsedSummary = None
            entry.collapsePhase = None
            state.session_changed.set()


def _set_tool_entry_collapse_phase(state: ScreenState, entry_id: int, phase: int) -> None:
    """Set the collapse animation phase for a tool entry."""
    with state.stream_lock:
        entry = _stream_entry(state, entry_id)
        if entry is not None and entry.kind == "tool" and entry.status != "running":
            entry.collapsePhase = phase
            state.session_changed.set()


def _collapse_tool_entry(state: ScreenState, entry_id: int, summary: str) -> None:
    """Collapse a tool entry to show only a summary line.

    Used for completed tools to reduce visual clutter in the transcript.
    """
    with state.stream_lock:
        entry = _stream_entry(state, entry_id)
        if entry is not None and entry.kind == "tool" and entry.status != "running":
            entry.collapsePhase = None
            entry.collapsed = True
            entry.collapsedSummary = summary
            state.session_changed.set()


def _get_running_tool_entries(state: ScreenState) -> list[TranscriptEntry]:
    """Get all transcript entries that are still in 'running' status."""
    with state.stream_lock:
        return [entry for entry in state.transcript if entry.kind == "tool" and entry.status == "running"]


def _finalize_dangling_running_tools(state: ScreenState) -> None:
    """Mark all running tools as errors when a turn ends unexpectedly.

    This happens when the model stops responding but tools are still active,
    indicating a potential sync issue or background process.
    """
    running = _get_running_tool_entries(state)
    if running:
        error_message = (
            f"{running[0].body}\n\n"
            "ERROR: Tool did not report a final result before the turn ended. "
            "This usually means the command kept running in the background "
            "or the tool lifecycle got out of sync."
        )
        _mark_running_tools_as_error(state, error_message)
        state.status = f"Previous turn ended with {len(running)} unfinished tool call(s)."


def _summarize_collapsed_tool_body(output: str) -> str:
    line = next(
        (line.strip() for line in output.split("\n") if line.strip()),
        "output collapsed",
    )
    return line[:140] + "..." if len(line) > 140 else line


def _finish_tool_entry(state: ScreenState, entry_id: int, status: str, body: str) -> None:
    """Store successful output collapsed, keeping failures visible.

    Called from the agent thread while the UI thread renders. Collapsing
    before the status/body change means no frame ever shows the full output
    for an instant and then shrinks it, which made the screen jump.
    """
    with state.stream_lock:
        entry = _stream_entry(state, entry_id)
        if entry is not None and entry.kind == "tool":
            entry.collapsedSummary = _summarize_collapsed_tool_body(body) if status == "success" else None
            entry.collapsePhase = None
            entry.collapsed = status == "success"
            entry.body = body
            entry.status = status
            state.session_changed.set()


def _reset_scroll_if_needed(state: ScreenState) -> None:
    """Reset scroll to bottom only if user has not manually scrolled away."""
    if not state.user_scrolled_away:
        state.transcript_scroll_offset = 0


def _session_memory(cwd: str) -> Any:
    """Return the process memory manager, creating the file-backed default."""
    from pepsicode.context.memory import create_memory_manager

    return create_memory_manager(cwd)


def _apply_tool_result_visual_state(
    entry: TranscriptEntry,
    tool_name: str,
    output: str,
    is_error: bool,
) -> None:
    """Apply tool result visual state to a transcript entry."""
    entry.status = "error" if is_error else "success"
    entry.body = f"ERROR: {output}" if is_error else output
    if is_error:
        entry.collapsed = False
        entry.collapsedSummary = None
        entry.collapsePhase = None
    else:
        entry.collapsed = True
        entry.collapsedSummary = _summarize_collapsed_tool_body(output)
        entry.collapsePhase = 3


def _mark_unfinished_tools(state_obj: Any) -> int:
    """Mark running tool entries as errors and clean up state. Returns count of affected entries."""
    count = 0
    for entry in state_obj.transcript:
        if entry.kind == "tool" and entry.status == "running":
            entry.status = "error"
            entry.body = (
                f"{entry.body}\n\n"
                "ERROR: Tool did not report a final result before the turn ended. "
                "This usually means the command kept running in the background "
                "or the tool lifecycle got out of sync."
            )
            entry.collapsed = False
            entry.collapsedSummary = None
            entry.collapsePhase = None
            state_obj.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
            count += 1
    if hasattr(state_obj, "pending_tool_runs"):
        state_obj.pending_tool_runs = {}
    state_obj.active_tool = None
    state_obj.active_tool_count = 0
    return count


def _sync_model_settings_state(args: TtyAppArgs, state: ScreenState) -> None:
    if not args.runtime or isinstance(args.model, MockModelAdapter):
        return
    if state.session:
        state.session.model_settings = model_settings_snapshot(args.runtime)
        state.session.messages = list(args.messages)
        if state.autosave:
            state.autosave.mark_dirty()
    if state.app_state:
        state.app_state.set_state(lambda current: replace(current, model=args.runtime["model"]))


def _initialize_screen_state(
    args: TtyAppArgs, resume_session: str | None, list_sessions_only: bool
) -> ScreenState | None:
    from . import app

    runtime, cwd, permissions = args.runtime, args.cwd, args.permissions
    # Session initialization
    session: SessionData | None = None

    if list_sessions_only:
        sessions = list_sessions()
        print(format_session_list(sessions))
        return None

    if resume_session:
        if resume_session == "latest":
            session = get_latest_session(workspace=str(Path(cwd).resolve()))
            if session:
                print(format_session_resume(session))
            else:
                print("No previous session found for this workspace.")
        else:
            session = load_session(resume_session)
            if not session:
                print(f"Session '{resume_session}' not found.")
                return None
            if not same_workspace(cwd, session.workspace):
                print(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
                return None
            print(format_session_resume(session))
    else:
        # Check for existing session in current workspace
        session = get_latest_session(workspace=str(Path(cwd).resolve()))
        if session:
            if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
                print(f"Previous session found: {session.session_id[:8]}")
            print("Use --resume to continue, or starting fresh session.")
            session = None

    fresh_session = session is None
    if fresh_session:
        session = create_new_session(workspace=str(Path(cwd).resolve()))

    _initialize_tty_session_permissions(permissions, session, fresh=fresh_session)
    restore_verification_state(args.tools, args.runtime, session.verification_state, session.messages)
    _restore_model_settings(args, session)

    # Initialize AppState store (Zustand-style)
    app_state_store = create_app_store(
        {
            "session_id": session.session_id,
            "workspace": cwd,
            "model": runtime.get("model", "unknown") if runtime else "unknown",
        }
    )

    # Initialize CostTracker -- reuse the one provided by the caller (so
    # sub-agent token usage recorded via the Task tool is visible) or create a
    # fresh one for this session.
    cost_tracker = args.cost_tracker or CostTracker()

    state = app.ScreenState(
        history=load_history_entries(),
        session=session,
        autosave=AutosaveManager(session),
        app_state=app_state_store,
        cost_tracker=cost_tracker,
    )
    state.history_index = len(state.history)

    if args.runtime and not isinstance(args.model, MockModelAdapter):
        problem = model_selection_error(args.runtime)
        if problem:
            app._open_settings_picker(args, state, "model", notice=problem)

    # Restore session state if resuming
    if session.messages:
        if not session.transcript_entries:
            rebuild_transcript(session)
        # Restore messages
        args.messages.clear()
        args.messages.extend(session.messages)

        # Restore transcript entries
        for entry_data in session.transcript_entries:
            entry = app._restore_transcript_entry(entry_data)
            state.transcript.append(entry)
        _sync_transcript_index(state)

        print(f"Restored {len(session.messages)} messages, {len(state.transcript)} transcript entries.")
        _emit_tty_hook(
            args,
            HookEvent.SESSION_RESUME,
            data={"session_id": session.session_id, "message_count": len(session.messages)},
        )
        _drain_tty_hook_notifications(args, state)

    _drain_tty_hook_notifications(args, state)

    return state
