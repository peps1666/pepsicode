from __future__ import annotations

import logging
import os
import threading
from bisect import bisect_right
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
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

_UNFINISHED_TOOL_ERROR = (
    "ERROR: Tool did not report a final result before the turn ended. "
    "This usually means the command kept running in the background or the tool lifecycle got out of sync."
)


@dataclass
class TtyAppArgs:
    runtime: dict | None
    tools: ToolRegistry
    model: ModelAdapter
    messages: list[ChatMessage]
    cwd: str
    permissions: PermissionManager
    context_manager: Any | None = None
    cost_tracker: CostTracker | None = None
    trace_manager: Any | None = None
    hook_engine: HookEngine | None = None
    memory: Any | None = None


def _emit_tty_hook(args: TtyAppArgs, event: HookEvent, *, data: dict[str, Any] | None = None) -> None:
    if args.hook_engine is None:
        return
    mode = getattr(args.permissions.mode, "value", str(args.permissions.mode))
    try:
        args.hook_engine.emit(
            event,
            HookContext(
                event=event, cwd=args.cwd, data=data or {}, metadata={"permission_mode": mode, "agent_scope": "main"}
            ),
        )
    except Exception as error:  # noqa: BLE001
        logging.debug("Hook event %s failed: %s", event.value, error)


def _drain_tty_hook_notifications(args: TtyAppArgs, state: ScreenState) -> None:
    if args.hook_engine is None:
        return
    from . import app

    for n in args.hook_engine.drain_notifications():
        app._push_transcript_entry(
            state, kind="assistant", body=f"[hook:{n.hook_id} {'ok' if n.success else 'error'}] {n.output}"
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
    blocks: list[list[str]] = field(default_factory=list)
    ends: list[int] = field(default_factory=list)
    headers: dict[int, int] = field(default_factory=dict)
    subagent_rows: dict[int, str] = field(default_factory=dict)
    thinking_stage_rows: dict[int, tuple[int, int]] = field(default_factory=dict)

    def __len__(self) -> int:
        return self.ends[-1] if self.ends else 0

    def __getitem__(self, index: int) -> str:
        if index < 0:
            index += len(self)
        if index < 0:
            raise IndexError(index)
        block_index = bisect_right(self.ends, index)
        return self.blocks[block_index][index - (self.ends[block_index - 1] if block_index else 0)]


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
    session: SessionData | None = None
    autosave: AutosaveManager | None = None
    io_worker: ThreadPoolExecutor | None = field(default=None, init=False, repr=False)
    io_wake: Callable[[], None] | None = field(default=None, init=False, repr=False)
    io_completions: SimpleQueue[Callable[[], None]] = field(default_factory=SimpleQueue, init=False, repr=False)
    autosave_pending: Future | None = field(default=None, init=False, repr=False)
    session_changed: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    cost_tracker: CostTracker | None = None
    agent_thread: Any = None
    agent_result: dict | None = None
    agent_lock: Any = None
    cancellation_event: threading.Event = field(default_factory=threading.Event, repr=False)
    input_queue: TurnInputQueue = field(default_factory=TurnInputQueue, repr=False)
    pending_inputs: list[dict] = field(default_factory=list)
    returned_inputs: list[str] = field(default_factory=list)
    pending_interrupt_send: str | None = None
    suppress_returned_input_ids: set[str] = field(default_factory=set)
    composer_actions: list[tuple[int, int, int, tuple[str, Any]]] = field(default_factory=list)
    tool_start_time: float | None = None
    streaming_entry_id: int | None = None
    stream_fragments: dict[int, list[str]] = field(default_factory=dict, init=False, repr=False)
    stream_lock: Any = field(default_factory=threading.RLock, init=False, repr=False)
    thinking_entry_id: int | None = None
    frame_renderer: FrameRenderer = field(default_factory=FrameRenderer, repr=False)
    home_sharks: IdleSharks = field(default_factory=IdleSharks, repr=False)
    home_sharks_visible: bool = False
    home_foreground: tuple[list[str], int, int, set[int]] | None = field(default=None, init=False, repr=False)
    trace_cache_key: tuple | None = field(default=None, init=False, repr=False)
    trace_cache_view: dict | None = field(default=None, init=False, repr=False)
    trace_cache_summary: str | None = field(default=None, init=False, repr=False)
    trace_refresh_deferred: bool = field(default=False, init=False, repr=False)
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
    expanded_activity_groups: set[int] = field(default_factory=set)
    activity_header_rows: dict[int, int] = field(default_factory=dict)
    activity_anchor: tuple[int, int] | None = None
    expanded_thinking_stages: set[tuple[int, int]] = field(default_factory=set)
    thinking_stage_rows: dict[int, tuple[int, int]] = field(default_factory=dict)
    thinking_stage_anchor: tuple[tuple[int, int], int] | None = None
    agent_panel_offset: int = 0
    agent_panel_selected_id: str | None = None
    agent_panel_detail_scroll: int = 0
    agent_panel_detail_key: tuple | None = field(default=None, init=False, repr=False)
    agent_panel_detail_view: dict | None = field(default=None, init=False, repr=False)
    subagent_row_traces: dict[int, str] = field(default_factory=dict)
    agent_panel_session: str | None = None
    agent_panel_live_ids: set[str] = field(default_factory=set)
    agent_panel_start_col: int | None = None
    agent_panel_actions: dict[int, tuple[str, Any]] = field(default_factory=dict)
    sidebar_mode: str = "auto"


def _sync_transcript_index(state: ScreenState) -> None:
    if state._indexed_transcript is not state.transcript or len(state.entry_by_id) != len(state.transcript):
        state.entry_by_id = {entry.id: entry for entry in state.transcript}
        state._indexed_transcript = state.transcript


def _stream_entry(state: ScreenState, entry_id: int) -> TranscriptEntry | None:
    _sync_transcript_index(state)
    return state.entry_by_id.get(entry_id)


def _merge_stream_fragments(state: ScreenState, entry_id: int) -> TranscriptEntry | None:
    fragments, entry = state.stream_fragments.pop(entry_id, None), _stream_entry(state, entry_id)
    if entry is not None and fragments:
        entry.body = "".join((entry.body, *fragments))
        state.session_changed.set()
    return entry


def _flush_stream_fragments(state: ScreenState) -> None:
    if state.stream_fragments:
        with state.stream_lock:
            for entry_id in tuple(state.stream_fragments):
                _merge_stream_fragments(state, entry_id)


def _sync_session_permissions(args: TtyAppArgs, state: ScreenState, *, mark_dirty: bool = False) -> None:
    if state.session:
        state.session.access_mode = args.permissions.access_mode.value
        state.session.permission_mode = args.permissions.mode.value
        state.session.plan_file_path = args.permissions.plan_file_path
        if mark_dirty and state.autosave:
            state.autosave.mark_dirty()


def _snapshot_session(args: TtyAppArgs, state: ScreenState) -> None:
    if (session := state.session) is None:
        return
    if state.io_worker is None and state.autosave:
        state.session_changed.clear()
        state.autosave.mark_dirty()
    with session._tree_lock:
        if not state.is_busy:
            record_messages(session, args.messages)
        live = session.messages if state.is_busy and session.tree else args.messages
        with state.stream_lock:
            _flush_stream_fragments(state)
            transcript = [
                {k: (None if k == "startedAt" else getattr(e, k)) for k in TranscriptEntry.__slots__}
                for e in state.transcript
            ]
        session.messages = [dict(m) for m in live]
        session.verification_state = snapshot_verification_state(args.tools, args.runtime)
        session.transcript_entries, session.history = transcript, list(state.history)
        session.permissions_summary = args.permissions.get_summary()
        session.skills, session.mcp_servers = args.tools.get_skills(), args.tools.get_mcp_servers()
        _sync_session_permissions(args, state)
        if args.runtime and not isinstance(args.model, MockModelAdapter):
            session.model_settings = model_settings_snapshot(args.runtime)


def _queue_ui_write(state: ScreenState, write: Callable, *args: Any) -> Future | None:
    if state.io_worker is None:
        write(*args)
        return None
    future = state.io_worker.submit(write, *args)
    future.add_done_callback(
        lambda r: logging.error("TUI persistence failed: %s", err) if (err := r.exception()) else None
    )
    return future


def _complete_input_write(state: ScreenState, write: Callable, complete: Callable[[Future], None]) -> None:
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
            state.io_completions.get_nowait()()
            changed = True
        except Empty:
            return changed


def _autosave_if_due(args: TtyAppArgs, state: ScreenState) -> float | None:
    from . import app

    if (autosave := state.autosave) is None:
        return None
    if state.session_changed.is_set():
        state.session_changed.clear()
        autosave.mark_dirty()
    if pending := state.autosave_pending:
        if not pending.done():
            return None
        state.autosave_pending = None
        if pending.exception():
            autosave.mark_dirty()
    if not autosave._dirty:
        return None
    if (remaining := autosave.interval - (app.time.time() - autosave._last_save_time)) > 0:
        return remaining
    if state.io_worker is None:
        app._snapshot_session(args, state)
        autosave.save_if_needed()
        return None
    if not autosave.session._tree_lock.acquire(blocking=False):
        return 0.016
    try:
        app._snapshot_session(args, state)
    finally:
        autosave.session._tree_lock.release()
    autosave._dirty, autosave._last_save_time = False, app.time.time()
    state.autosave_pending = _queue_ui_write(state, app.save_session, autosave.session)
    return None


def _get_session_stats(args: TtyAppArgs, state: ScreenState) -> dict[str, int]:
    return {
        "transcriptCount": len(state.transcript),
        "messageCount": len(args.messages),
        "skillCount": len(args.tools.get_skills()),
        "mcpCount": len(args.tools.get_mcp_servers()),
    }


def _push_transcript_entry(state: ScreenState, **kwargs: Any) -> int:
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
    entry = TranscriptEntry(**{k: v for k, v in data.items() if k != "imagePreviews"})
    if entry.kind == "thinking":
        # Process-local monotonic timestamps cannot survive a restart, and a restored
        # thought is never actively streaming.
        entry.startedAt = None
        if entry.status == "running":
            entry.status = None
    return entry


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
        logging.getLogger(__name__).warning("Could not restore session model settings: %s", error)


def _initialize_tty_session_permissions(permissions: PermissionManager, session: SessionData, *, fresh: bool) -> None:
    permissions.set_access_mode(session.access_mode)
    if fresh:
        session.plan_file_path = permissions.enter_plan_mode()
        session.permission_mode, session._default_plan_start = permissions.mode.value, True
    else:
        permissions.restore_plan_state(session.permission_mode, session.plan_file_path)


def _restore_session_into_state(args: TtyAppArgs, state: ScreenState, session: SessionData) -> None:
    from . import app

    if not same_workspace(args.cwd, session.workspace):
        raise ValueError(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
    args.messages = list(session.messages)
    args.tools.restore_loaded_tools(session.loaded_tools)
    restore_verification_state(args.tools, args.runtime, session.verification_state, session.messages)
    state.latest_usage = state.usage_stats_key = None
    if args.context_manager is not None:
        args.context_manager.select_branch(args.messages, args.cwd, args.permissions)
    args.permissions.mode, args.permissions.plan_file_path = args.permissions.access_mode, None
    args.permissions.set_access_mode(session.access_mode)
    args.permissions.restore_plan_state(session.permission_mode, session.plan_file_path)
    _restore_model_settings(args, session)
    state.session, state.autosave = session, AutosaveManager(session)
    state.session_changed.clear()
    if not session.transcript_entries and session.messages:
        rebuild_transcript(session)
    state.transcript = [app._restore_transcript_entry(entry) for entry in session.transcript_entries]
    _sync_transcript_index(state)
    state.next_entry_id = max((e.id for e in state.transcript), default=0) + 1
    state.expanded_activity_groups.clear()
    state.expanded_thinking_stages.clear()
    state.activity_anchor = state.thinking_stage_anchor = state.resume_picker_sessions = None
    state.transcript_scroll_offset = state.transcript_total_lines = state.resume_picker_index = state.cursor_offset = 0
    state.user_scrolled_away, state.input, state.status = False, "", f"Resumed session {session.session_id[:8]}"


def _set_tool_failed(entry: TranscriptEntry, body: str) -> None:
    entry.status, entry.body, entry.collapsed, entry.collapsedSummary, entry.collapsePhase = (
        "error",
        body,
        False,
        None,
        None,
    )


def _mark_running_tools_as_error(state: ScreenState, message: str) -> None:
    with state.stream_lock:
        for entry in state.transcript:
            if entry.kind == "tool" and entry.status == "running":
                _set_tool_failed(entry, message)
                state.session_changed.set()
                state.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
        if any(e.kind == "tool" and e.status == "error" for e in state.transcript):
            state.active_tool = None


def _set_tool_entry(state: ScreenState, entry_id: int, status: str, body: str, *, collapse_success: bool) -> None:
    with state.stream_lock:
        entry = _stream_entry(state, entry_id)
        if entry is not None and entry.kind == "tool":
            ok_collapse = collapse_success and status == "success"
            entry.status, entry.body, entry.collapsed = status, body, ok_collapse
            entry.collapsedSummary = _summarize_collapsed_tool_body(body) if ok_collapse else None
            entry.collapsePhase = None
            state.session_changed.set()


def _update_tool_entry(state: ScreenState, entry_id: int, status: str, body: str) -> None:
    _set_tool_entry(state, entry_id, status, body, collapse_success=False)


def _finalize_dangling_running_tools(state: ScreenState) -> None:
    with state.stream_lock:
        running = [e for e in state.transcript if e.kind == "tool" and e.status == "running"]
    if running:
        _mark_running_tools_as_error(state, f"{running[0].body}\n\n{_UNFINISHED_TOOL_ERROR}")
        state.status = f"Previous turn ended with {len(running)} unfinished tool call(s)."


def _summarize_collapsed_tool_body(output: str) -> str:
    line = next((ln.strip() for ln in output.split("\n") if ln.strip()), "output collapsed")
    return line[:140] + "..." if len(line) > 140 else line


def _finish_tool_entry(state: ScreenState, entry_id: int, status: str, body: str) -> None:
    _set_tool_entry(state, entry_id, status, body, collapse_success=True)


def _reset_scroll_if_needed(state: ScreenState) -> None:
    if not state.user_scrolled_away:
        state.transcript_scroll_offset = 0


def _session_memory(cwd: str) -> Any:
    from pepsicode.context.memory import create_memory_manager

    return create_memory_manager(cwd)


def _apply_tool_result_visual_state(entry: TranscriptEntry, tool_name: str, output: str, is_error: bool) -> None:
    if is_error:
        _set_tool_failed(entry, f"ERROR: {output}")
    else:
        entry.status, entry.body, entry.collapsed = "success", output, True
        entry.collapsedSummary, entry.collapsePhase = _summarize_collapsed_tool_body(output), 3


def _mark_unfinished_tools(state_obj: Any) -> int:
    count = 0
    for entry in state_obj.transcript:
        if entry.kind == "tool" and entry.status == "running":
            _set_tool_failed(entry, f"{entry.body}\n\n{_UNFINISHED_TOOL_ERROR}")
            state_obj.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
            count += 1
    if hasattr(state_obj, "pending_tool_runs"):
        state_obj.pending_tool_runs = {}
    state_obj.active_tool, state_obj.active_tool_count = None, 0
    return count


def _sync_model_settings_state(args: TtyAppArgs, state: ScreenState) -> None:
    if args.runtime and not isinstance(args.model, MockModelAdapter) and state.session:
        state.session.model_settings = model_settings_snapshot(args.runtime)
        state.session.messages = list(args.messages)
        if state.autosave:
            state.autosave.mark_dirty()


def _initialize_screen_state(
    args: TtyAppArgs, resume_session: str | None, list_sessions_only: bool
) -> ScreenState | None:
    from . import app

    cwd, workspace = args.cwd, str(Path(args.cwd).resolve())
    if list_sessions_only:
        print(format_session_list(list_sessions()))
        return None
    session: SessionData | None = None
    if resume_session == "latest":
        session = get_latest_session(workspace=workspace)
        print(format_session_resume(session) if session else "No previous session found for this workspace.")
    elif resume_session:
        if not (session := load_session(resume_session)):
            print(f"Session '{resume_session}' not found.")
            return None
        if not same_workspace(cwd, session.workspace):
            print(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
            return None
        print(format_session_resume(session))
    elif existing := get_latest_session(workspace=workspace):
        if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
            print(f"Previous session found: {existing.session_id[:8]}")
        print("Use --resume to continue, or starting fresh session.")
    fresh = session is None
    session = create_new_session(workspace=workspace) if fresh else session
    assert session is not None
    _initialize_tty_session_permissions(args.permissions, session, fresh=fresh)
    restore_verification_state(args.tools, args.runtime, session.verification_state, session.messages)
    _restore_model_settings(args, session)
    state = app.ScreenState(
        history=load_history_entries(),
        session=session,
        autosave=AutosaveManager(session),
        cost_tracker=args.cost_tracker or CostTracker(),
    )
    state.history_index = len(state.history)
    if (
        args.runtime
        and not isinstance(args.model, MockModelAdapter)
        and (problem := model_selection_error(args.runtime))
    ):
        app._open_settings_picker(args, state, "model", notice=problem)
    if session.messages:
        if not session.transcript_entries:
            rebuild_transcript(session)
        args.messages[:] = session.messages
        state.transcript.extend(app._restore_transcript_entry(d) for d in session.transcript_entries)
        _sync_transcript_index(state)
        print(f"Restored {len(session.messages)} messages, {len(state.transcript)} transcript entries.")
        _emit_tty_hook(
            args,
            HookEvent.SESSION_RESUME,
            data={"session_id": session.session_id, "message_count": len(session.messages)},
        )
    _drain_tty_hook_notifications(args, state)
    return state
