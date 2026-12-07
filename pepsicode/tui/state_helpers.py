"""TTY state, session persistence and composer history."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast

from pepsicode.cli.cli_commands import find_matching_slash_commands, get_slash_commands
from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.session import AutosaveManager, SessionData, SessionMetadata, same_workspace
from pepsicode.core.session_tree import rebuild_transcript, record_messages
from pepsicode.core.state import AppState, Store
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.hooks import HookContext, HookEngine, HookEvent
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_settings import apply_model_settings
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


class _ThrottledRenderer:
    """Coalesces rapid rerender() calls into at most one actual render per interval.

    THREAD SAFETY: The actual render function (_render_fn) is ONLY executed on
    the thread that calls ``flush()`` or ``force()``.  ``request()`` never
    invokes the render function directly -- it only marks a pending flag.  This
    ensures that background threads (agent, collapse timer) can safely call
    ``request()`` without writing to stdout concurrently with the main UI
    thread.
    """

    __slots__ = ("_render_fn", "_min_interval", "_pending", "_last_render_time", "_lock")

    def __init__(self, render_fn: Callable[[], None], min_interval: float = 0.033) -> None:
        self._render_fn = render_fn
        self._min_interval = min_interval  # ~30 fps cap (sufficient for terminal UI)
        self._pending = False
        self._last_render_time: float = 0.0
        self._lock = threading.Lock()

    def request(self) -> None:
        """Mark that a rerender is needed.

        This method is safe to call from any thread.  It never invokes the
        render function -- the actual render happens on the next ``flush()``
        call from the main event loop.
        """
        with self._lock:
            self._pending = True

    def flush(self) -> None:
        """Execute a pending render if the throttle interval has elapsed.

        Must be called from the main UI thread only.
        """
        from pepsicode.tui import app

        now = app.time.monotonic()
        with self._lock:
            if not self._pending:
                return
            elapsed = now - self._last_render_time
            if elapsed < self._min_interval:
                return  # Still within throttle window -- defer
            self._pending = False
            self._last_render_time = now
        self._render_fn()

    def force(self) -> None:
        """Unconditionally render now, ignoring throttle.

        Must be called from the main UI thread only.
        """
        from pepsicode.tui import app

        with self._lock:
            self._pending = False
            self._last_render_time = app.time.monotonic()
        self._render_fn()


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
    if args.hook_engine is None:
        return
    for notification in args.hook_engine.drain_notifications():
        marker = "ok" if notification.success else "error"
        _push_transcript_entry(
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
    streaming_text: str = ""
    # The model's reasoning streams into its own entry, separate from answer text.
    thinking_entry_id: int | None = None
    frame_renderer: FrameRenderer = field(default_factory=FrameRenderer, repr=False)
    home_sharks: IdleSharks = field(default_factory=IdleSharks, repr=False)
    home_sharks_visible: bool = False
    # Mouse text selection (drawn by frame_renderer.selection or row_highlights).
    selection_dragging: bool = False
    selection_notice: str | None = None
    transcript_top_row: int = 0
    transcript_content_cols: int = 0
    transcript_rendered_lines: list[str] = field(default_factory=list, repr=False)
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


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


def _snapshot_session(args: TtyAppArgs, state: ScreenState) -> None:
    """Copy live state before every save, including an in-progress transcript."""
    if state.session is None:
        return
    if not state.is_busy:
        record_messages(state.session, args.messages)
    with state.session._tree_lock:
        live: list[dict[str, Any]] | list[ChatMessage] = (
            state.session.messages if state.is_busy and state.session.tree else args.messages
        )
        messages = [dict(message) for message in live]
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
        for entry in list(state.transcript)
    ]
    verification = snapshot_verification_state(args.tools, args.runtime)
    if state.autosave and (
        state.session.messages != messages
        or state.session.transcript_entries != transcript
        or state.session.history != state.history
        or state.session.verification_state != verification
    ):
        state.autosave.mark_dirty()
    state.session.messages = messages
    state.session.verification_state = verification
    state.session.transcript_entries = transcript
    state.session.history = list(state.history)
    state.session.permissions_summary = args.permissions.get_summary()
    state.session.skills = args.tools.get_skills()
    state.session.mcp_servers = args.tools.get_mcp_servers()
    state.session.access_mode = args.permissions.access_mode.value
    state.session.permission_mode = args.permissions.mode.value
    state.session.plan_file_path = args.permissions.plan_file_path
    if args.runtime and not isinstance(args.model, MockModelAdapter):
        state.session.model_settings = model_settings_snapshot(args.runtime)


def _collect_agent_result(args: TtyAppArgs, state: ScreenState) -> bool:
    result, lock = state.agent_result, state.agent_lock
    if result is None or lock is None:
        return False
    with lock:
        if not result.get("done"):
            return False
        if result.get("messages") is not None:
            args.messages = result["messages"]
        result["done"] = False
    if state.returned_inputs:
        state.input = "\n\n".join([*state.returned_inputs, *([state.input] if state.input else [])])
        state.returned_inputs = []
        state.cursor_offset = len(state.input)
    _snapshot_session(args, state)
    if state.autosave:
        state.autosave.mark_dirty()
    return True


def _sync_model_settings_state(args: TtyAppArgs, state: ScreenState) -> None:
    runtime = args.runtime
    if not runtime or isinstance(args.model, MockModelAdapter):
        return
    if state.session:
        state.session.model_settings = model_settings_snapshot(runtime)
        state.session.messages = [dict(message) for message in args.messages]
        if state.autosave:
            state.autosave.mark_dirty()
    if state.app_state:
        state.app_state.set_state(lambda current: replace(current, model=runtime["model"]))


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
    entry_id = state.next_entry_id
    state.next_entry_id += 1
    if kwargs.get("kind") == "tool":
        kwargs.setdefault("toolSummary", kwargs.get("body"))
    state.transcript.append(TranscriptEntry(id=entry_id, **kwargs))
    return entry_id


def _restore_transcript_entry(data: dict[str, Any]) -> TranscriptEntry:
    # Sessions saved while thumbnails were enabled may still contain this field.
    return TranscriptEntry(**{key: value for key, value in data.items() if key != "imagePreviews"})


def _session_rows_for_picker(cwd: str) -> list[SessionMetadata]:
    from pepsicode.tui import app

    return app.list_sessions(workspace=cwd)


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
        logging.getLogger("pepsicode.tui.app").warning("Could not restore session model settings: %s", error)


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
    if not same_workspace(args.cwd, session.workspace):
        raise ValueError(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
    args.messages = cast(list[ChatMessage], list(session.messages))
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
    if not session.transcript_entries and session.messages:
        rebuild_transcript(session)
    state.transcript = [_restore_transcript_entry(entry) for entry in session.transcript_entries]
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


def _open_resume_picker(args: TtyAppArgs, state: ScreenState) -> None:
    sessions = _session_rows_for_picker(args.cwd)
    if not sessions:
        state.status = "No saved sessions found."
        _push_transcript_entry(state, kind="assistant", body="No saved sessions found.")
        return
    state.resume_picker_sessions = sessions
    state.resume_picker_index = 0
    state.input = ""
    state.cursor_offset = 0
    state.status = "Select a session to resume"


def _resume_session_by_id(args: TtyAppArgs, state: ScreenState, session_id: str) -> bool:
    from pepsicode.tui import app

    session = app.load_session(session_id)
    if not session:
        state.status = f"Session '{session_id}' not found."
        _push_transcript_entry(state, kind="assistant", body=f"Session '{session_id}' not found.")
        return False
    try:
        _restore_session_into_state(args, state, session)
    except ValueError as error:
        state.status = str(error)
        _push_transcript_entry(state, kind="assistant", body=str(error))
        return False
    _push_transcript_entry(
        state,
        kind="assistant",
        body=f"Session {session.session_id[:8]} resumed ({len(session.messages)} messages loaded).",
    )
    _emit_tty_hook(
        args,
        HookEvent.SESSION_RESUME,
        data={"session_id": session.session_id, "message_count": len(session.messages)},
    )
    _drain_tty_hook_notifications(args, state)
    return True


def _history_up(state: ScreenState) -> bool:
    if not state.history or state.history_index <= 0:
        return False
    if state.history_index == len(state.history):
        state.history_draft = state.input
    state.history_index -= 1
    state.input = state.history[state.history_index] if state.history_index < len(state.history) else ""
    state.cursor_offset = len(state.input)
    state.composer_scroll_row = 0
    return True


def _history_down(state: ScreenState) -> bool:
    if state.history_index >= len(state.history):
        return False
    state.history_index += 1
    state.input = (
        state.history_draft
        if state.history_index == len(state.history)
        else (state.history[state.history_index] if state.history_index < len(state.history) else "")
    )
    state.cursor_offset = len(state.input)
    state.composer_scroll_row = 0
    return True


def _get_visible_commands(input_text: str, cwd: str | None = None) -> list[Any]:
    if not input_text.startswith("/"):
        return []
    if input_text == "/":
        return get_slash_commands(cwd)
    matches = find_matching_slash_commands(input_text, cwd)
    return [cmd for cmd in get_slash_commands(cwd) if getattr(cmd, "usage", str(cmd)) in matches]


def _toggle_sidebar(state: ScreenState, mode: str | None = None) -> str:
    if mode is not None:
        normalized = mode.strip().lower()
        mapping = {"on": "open", "open": "open", "off": "closed", "closed": "closed", "auto": "auto"}
        target = mapping.get(normalized)
        if target is None:
            return "Usage: /panel [on|off|auto]"
        state.sidebar_mode = target
    elif state.sidebar_mode == "open":
        state.sidebar_mode = "closed"
    elif state.sidebar_mode == "closed":
        state.sidebar_mode = "open"
    else:
        has_data = bool(
            state.agent_panel_start_col is not None
            or (
                state.session
                and (
                    state.session.agent_traces.has_records()
                    or state.session.agent_traces.persistence_error
                    or bool(state.session.task_control.get("todos"))
                )
            )
        )
        state.sidebar_mode = "closed" if has_data else "open"
    labels = {"open": "右侧面板：已展开", "closed": "右侧面板：已收起", "auto": "右侧面板：自动显示"}
    return labels[state.sidebar_mode]
