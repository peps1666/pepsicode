"""pepsicode Python TTY Application.

This module implements the full-screen terminal user interface for pepsicode,
including:
- Real-time transcript rendering with tool output collapsing
- Interactive permission approval prompts
- Background agent thread management
- Keyboard event handling and command routing
- Session persistence and autosave
"""

from __future__ import annotations

import logging
import math
import os
import random
import struct
import sys
import threading
import time
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from itertools import groupby
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any

from pepsicode.agents.status import format_trace_view, session_trace_view
from pepsicode.branding import terminal_mark
from pepsicode.cli.cli_commands import (
    expand_prompt_command,
    find_matching_slash_commands,
    get_slash_commands,
    try_handle_local_command,
)
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut
from pepsicode.cli.model_commands import update_session_model_settings
from pepsicode.context.context_manager import ContextManager
from pepsicode.context.history import load_history_entries, save_history_entries
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn_stream
from pepsicode.core.background_tasks import list_background_tasks
from pepsicode.core.input_queue import InputMode, TurnInputQueue
from pepsicode.core.session import (
    AutosaveManager,
    SessionData,
    SessionMetadata,
    create_new_session,
    delete_session,
    format_session_list,
    format_session_resume,
    get_latest_session,
    list_sessions,
    load_session,
    same_workspace,
    save_session,
)
from pepsicode.core.session_tree import (
    checkout_entry,
    copy_session,
    prepare_regeneration,
    rebuild_transcript,
    record_messages,
    recording_session,
    tree_view,
)
from pepsicode.core.state import AppState, Store, create_app_store
from pepsicode.core.verification import restore_verification_state, run_verified_turn, snapshot_verification_state
from pepsicode.hooks import HookContext, HookEngine, HookEvent
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.assistant_text import parse_assistant_text
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import (
    apply_model_settings,
    image_input_error,
    model_display_name,
    model_selection_error,
    update_context_window,
)
from pepsicode.llm.provider_setup import probe_provider_setup, save_provider_setup
from pepsicode.llm.providers import PROVIDERS, model_settings_snapshot, provider_runtime
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools import create_default_tool_registry
from pepsicode.tui.agent_panel import panel_width, render_agent_panel, render_agent_strip
from pepsicode.tui.chrome import (
    ACCENT,
    BOLD,
    BORDER,
    BRAND_LIME,
    BRAND_LIME_DIM,
    BRIGHT_CYAN,
    BRIGHT_RED,
    BRIGHT_WHITE,
    CYAN,
    DIM,
    HIGHLIGHT_BG,
    ICON_DOT,
    ITALIC,
    PLAN_ACCENT,
    RESET,
    SUBTLE,
    SURFACE_BG,
    TEXT,
    TEXT_FAINT,
    USER_BG,
    YELLOW,
    _cached_terminal_size,
    center_box_frame,
    get_permission_prompt_max_scroll_offset,
    invalidate_terminal_size_cache,
    pad_plain,
    paint_row,
    render_banner,
    render_box,
    render_divider,
    render_footer_bar,
    render_panel,
    render_permission_prompt,
    render_progress_bar,
    render_slash_menu,
    render_status_line,
    render_tool_panel,
    spinner_char,
    string_display_width,
    strip_ansi,
    truncate_path_middle,
    truncate_plain,
    wrap_text,
)
from pepsicode.tui.clipboard import copy_to_clipboard
from pepsicode.tui.clipboard_image import read_clipboard_image
from pepsicode.tui.command_picker import CommandOption, CommandPicker, render_command_picker
from pepsicode.tui.idle_sharks import FRAME_INTERVAL, IdleSharks, can_render
from pepsicode.tui.image_input import image_message, pasted_image_path
from pepsicode.tui.input import (
    line_edge_offset,
    move_cursor_vertical,
    render_input_prompt,
    render_multiline_input,
)
from pepsicode.tui.input_parser import (
    KeyEvent,
    MouseEvent,
    ParsedInputEvent,
    PasteEvent,
    TerminalInputDecoder,
    TextEvent,
    WheelEvent,
)
from pepsicode.tui.markdown import render_markdownish
from pepsicode.tui.provider_wizard import ProviderWizard, create_provider_wizard, render_provider_wizard, wizard_event
from pepsicode.tui.screen import (
    FrameRenderer,
    Selection,
    enter_alternate_screen,
    exit_alternate_screen,
    hide_cursor,
    show_cursor,
    slice_columns,
)
from pepsicode.tui.settings_picker import (
    PERMISSION_OPTIONS,
    SettingsPicker,
    create_permissions_picker,
    create_settings_picker,
    render_settings_picker,
)
from pepsicode.tui.transcript import (
    get_transcript_max_scroll_offset,
    render_tool_activity,
    render_transcript,
)
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import ChatMessage, ModelAdapter, StreamToken
from pepsicode.usage import usage_snapshot
from pepsicode.version import DISPLAY_VERSION
from pepsicode.workspace import resolve_tool_path

# ---------------------------------------------------------------------------
# Terminal size -- use unified cache from chrome module
# ---------------------------------------------------------------------------

# Alias to the single canonical implementation in chrome.py
_get_terminal_size = _cached_terminal_size


# ---------------------------------------------------------------------------
# Throttled renderer
# ---------------------------------------------------------------------------


def _ui_clock() -> float:
    # CPython 3.11/3.12 monotonic() on Windows can advance in 15.625 ms steps.
    return time.perf_counter()


class _ThrottledRenderer:
    """Coalesces rapid rerender() calls into at most one actual render per interval.

    THREAD SAFETY: The actual render function (_render_fn) is ONLY executed on
    the thread that calls ``flush()`` or ``force()``.  ``request()`` never
    invokes the render function directly -- it only marks a pending flag.  This
    ensures that background threads (agent, collapse timer) can safely call
    ``request()`` without writing to stdout concurrently with the main UI
    thread.
    """

    __slots__ = ("_render_fn", "_min_interval", "_pending", "_last_render_time", "_lock", "_wake")

    def __init__(
        self, render_fn: Callable[[], None], min_interval: float = 0.016, *, wake: Callable[[], None] | None = None
    ) -> None:
        self._render_fn = render_fn
        self._min_interval = min_interval
        self._pending = False
        self._last_render_time: float = 0.0
        self._lock = threading.Lock()
        self._wake = wake

    def request(self) -> None:
        """Mark that a rerender is needed.

        This method is safe to call from any thread.  It never invokes the
        render function -- the actual render happens on the next ``flush()``
        call from the main event loop.
        """
        with self._lock:
            first = not self._pending
            self._pending = True
        if first and self._wake is not None:
            self._wake()

    def deadline(self, *, include_idle: bool = False) -> float | None:
        with self._lock:
            return self._last_render_time + self._min_interval if self._pending or include_idle else None

    def flush(self, idle_render: Callable[[], None] | None = None) -> None:
        """Execute a pending render if the throttle interval has elapsed.

        Must be called from the main UI thread only.
        """
        now = _ui_clock()
        with self._lock:
            render = self._render_fn if self._pending else idle_render
            if render is None:
                return
            if now < self._last_render_time + self._min_interval:
                return  # Still within throttle window -- defer
            self._pending = False
            self._last_render_time = now
        render()

    def force(self) -> None:
        """Unconditionally render now, ignoring throttle.

        Must be called from the main UI thread only.
        """
        with self._lock:
            self._pending = False
            self._last_render_time = _ui_clock()
        self._render_fn()


class _TerminalWakeup:
    """Wait for native input readiness, background work or the next UI timer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pipe: tuple[int, int] | None = None
        self._event = threading.Event()
        self.resized = False
        self._console = None
        self._native_event = None
        self._native_timer = None
        self._kernel = None
        self._skip_console_once = False
        if sys.platform != "win32":
            self._pipe = os.pipe()
            for fd in self._pipe:
                os.set_blocking(fd, False)
            return

        import ctypes
        from ctypes import wintypes

        try:
            kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel.GetStdHandle.restype = wintypes.HANDLE
            kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateEventW.restype = wintypes.HANDLE
            kernel.WaitForMultipleObjects.argtypes = [
                wintypes.DWORD,
                ctypes.POINTER(wintypes.HANDLE),
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel.WaitForMultipleObjects.restype = wintypes.DWORD
            for function in (kernel.SetEvent, kernel.CloseHandle):
                function.argtypes = [wintypes.HANDLE]
            for function in (kernel.PeekConsoleInputW, kernel.ReadConsoleInputW):
                function.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            console = kernel.GetStdHandle(-10)
            if kernel.GetConsoleMode(console, ctypes.byref(wintypes.DWORD())):
                self._native_event = kernel.CreateEventW(None, False, False, None)
                if self._native_event:
                    self._console = console
                    self._kernel = kernel
                    self._native_timer = self._open_precise_timer()
        except (AttributeError, OSError, TypeError, ValueError):
            pass

    def _open_precise_timer(self) -> Any:
        """Use the high-resolution timer available on current Windows consoles."""
        import ctypes
        from ctypes import wintypes

        create_timer = getattr(self._kernel, "CreateWaitableTimerExW", None)
        if create_timer is None:
            return None
        create_timer.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        create_timer.restype = wintypes.HANDLE
        self._kernel.SetWaitableTimer.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_longlong),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
        ]
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION and TIMER_MODIFY_STATE | SYNCHRONIZE.
        return create_timer(None, None, 2, 0x100002)

    def notify(self) -> None:
        with self._lock:
            if self._pipe is not None:
                try:
                    os.write(self._pipe[1], b"\0")
                except BlockingIOError:
                    pass  # A full pipe is already readable.
            elif self._native_event is not None:
                self._kernel.SetEvent(self._native_event)
            else:
                self._event.set()

    def wait(self, timeout: float | None, *, active: bool) -> bool:
        """Return true when stdin can be read without blocking."""
        if self._pipe is not None:
            import select

            fd = sys.stdin.fileno()
            read_fd = self._pipe[0]
            ready, _, _ = select.select([fd, read_fd], [], [], timeout)
            if read_fd in ready:
                try:
                    os.read(read_fd, 4096)
                except BlockingIOError:
                    pass
            return fd in ready

        import msvcrt

        if msvcrt.kbhit():
            self._skip_console_once = False
            return True
        if self._native_event is not None:
            import ctypes
            from ctypes import wintypes

            # msvcrt ignores non-key records. A signalled console with no
            # readable key must yield to the timers instead of spinning.
            handles = [self._native_event]
            if self._skip_console_once:
                timeout = min(0.016, timeout) if timeout is not None else 0.016
            else:
                handles.append(self._console)
            console_index = 1 if len(handles) > 1 else None
            millis = 0xFFFFFFFF if timeout is None else math.ceil(timeout * 1000)
            if self._native_timer is not None and timeout is not None and timeout > 0:
                due = ctypes.c_longlong(-max(1, math.ceil(timeout * 10_000_000)))
                if self._kernel.SetWaitableTimer(self._native_timer, ctypes.byref(due), 0, None, None, False):
                    handles.append(self._native_timer)
                    millis = 0xFFFFFFFF
            array = (wintypes.HANDLE * len(handles))(*handles)
            result = self._kernel.WaitForMultipleObjects(len(handles), array, False, millis)
            if result != 0xFFFFFFFF:
                self._skip_console_once = False
                if result != console_index:
                    return False
                if msvcrt.kbhit():
                    return True
                self._skip_console_once = self._discard_console_notifications()
                return False
            with self._lock:
                self._kernel.CloseHandle(self._native_event)
                self._native_event = None

        # Redirected stdin and test consoles still get instant worker wakeups.
        poll = 0.016 if active else 0.1
        self._event.wait(min(poll, timeout) if timeout is not None else poll)
        self._event.clear()
        return False

    def _discard_console_notifications(self) -> bool:
        """Consume non-key notifications and indicate if more records remain."""
        import ctypes
        from ctypes import wintypes

        # INPUT_RECORD has a WORD type, two alignment bytes and a 16-byte union.
        record = ctypes.create_string_buffer(20)
        count = wintypes.DWORD()
        for _ in range(64):
            if not self._kernel.PeekConsoleInputW(self._console, record, 1, ctypes.byref(count)) or not count.value:
                return False
            event_type, key_down, _, virtual_key, _, char, _ = struct.unpack("<H2xiHHHHI", record.raw)
            # Ordinary key-up records can remain after getwch consumes a
            # key press. Alt release can carry a composed character.
            key_press = key_down and (char or virtual_key not in (0x10, 0x11, 0x12))
            alt_character = not key_down and virtual_key == 0x12 and char
            if event_type == 1 and (key_press or alt_character):
                return True
            if not self._kernel.ReadConsoleInputW(self._console, record, 1, ctypes.byref(count)):
                return True
            self.resized |= event_type == 4  # WINDOW_BUFFER_SIZE_EVENT
        return True

    def close(self) -> None:
        with self._lock:
            if self._pipe is not None:
                for fd in self._pipe:
                    os.close(fd)
                self._pipe = None
            if self._native_event is not None:
                self._kernel.CloseHandle(self._native_event)
                self._native_event = None
            if self._native_timer is not None:
                self._kernel.CloseHandle(self._native_timer)
                self._native_timer = None


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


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
    remaining = autosave.interval - (time.time() - autosave._last_save_time)
    if remaining > 0:
        return remaining
    if state.io_worker is None:
        _snapshot_session(args, state)
        autosave.save_if_needed()
        return None
    if not autosave.session._tree_lock.acquire(blocking=False):
        # A core checkpoint or an explicit save may be writing this session.
        return 0.016
    try:
        _snapshot_session(args, state)
    finally:
        autosave.session._tree_lock.release()
    autosave._dirty = False
    autosave._last_save_time = time.time()
    state.autosave_pending = _queue_ui_write(state, save_session, autosave.session)
    return None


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
    _restore_returned_inputs(state)
    if state.io_worker is None:
        _snapshot_session(args, state)
    if state.autosave:
        state.autosave.mark_dirty()
    return True


def _restore_returned_inputs(state: ScreenState) -> None:
    with state.stream_lock:
        returned, state.returned_inputs = state.returned_inputs, []
    if returned:
        state.input = "\n\n".join([*returned, *([state.input] if state.input else [])])
        state.cursor_offset = len(state.input)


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


def _open_settings_picker(
    args: TtyAppArgs,
    state: ScreenState,
    kind: str,
    *,
    notice: str = "",
    return_input: str = "",
    provider: str | None = None,
) -> None:
    if kind == "permissions":
        state.settings_picker = create_permissions_picker(args.permissions.access_mode.value)
        state.input = ""
        state.cursor_offset = 0
        return
    if kind != "provider" and (not args.runtime or isinstance(args.model, MockModelAdapter)):
        _push_transcript_entry(
            state, kind="assistant", status="error", body="Mock 模式下无法选择模型或思考强度，请先配置 API。"
        )
        return
    try:
        candidate = provider_runtime(args.runtime or {"model": "mock"}, provider)
        if kind != "provider":
            refresh_model_catalog(candidate)
            if candidate is args.runtime:
                update_context_window(candidate, args.context_manager)
        state.settings_picker = create_settings_picker(candidate, kind, notice=notice, return_input=return_input)
    except ValueError as error:
        _push_transcript_entry(state, kind="assistant", status="error", body=str(error))
        return
    state.input = ""
    state.cursor_offset = 0


def _handle_settings_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    picker = state.settings_picker
    if picker is None:
        return
    if picker.kind == "permissions":
        if isinstance(event, KeyEvent):
            if event.name == "escape":
                state.settings_picker = None
            elif event.name in {"up", "down"}:
                picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
            elif event.name == "return":
                option = picker.options[picker.selected]
                if option.value == "__workspace_default__":
                    state.settings_picker = None
                    _handle_input(args, state, rerender, "/permissions default")
                    rerender()
                    return
                try:
                    args.permissions.set_access_mode(option.value)
                    if state.session:
                        state.session.access_mode = option.value
                        state.session.permission_mode = args.permissions.mode.value
                        state.session.plan_file_path = args.permissions.plan_file_path
                        if state.autosave:
                            state.autosave.mark_dirty()
                            _queue_ui_write(state, save_session, state.session)
                except (ValueError, OSError) as error:
                    picker.error = str(error)
                else:
                    _push_transcript_entry(state, kind="assistant", body=f"权限模式：{option.label} √")
                    state.settings_picker = None
        rerender()
        return
    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "r":
        candidate = provider_runtime(args.runtime or {"model": "mock"}, picker.provider)
        if picker.kind != "provider":
            refresh_model_catalog(candidate, force=True)
            if candidate is args.runtime:
                update_context_window(candidate, args.context_manager)
        updated = create_settings_picker(candidate, picker.kind, return_input=picker.return_input)
        updated.persist = picker.persist
        state.settings_picker = updated
        rerender()
        return
    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "s":
        picker.persist = not picker.persist
    elif isinstance(event, KeyEvent):
        if event.name == "escape":
            state.input = picker.return_input
            state.cursor_offset = len(state.input)
            state.settings_picker = None
        elif event.name in {"up", "down"} and picker.options:
            picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
        elif event.name == "return" and picker.options:
            option = picker.options[picker.selected]
            if picker.kind == "provider":
                if option.value == "__add__":
                    state.settings_picker = None
                    state.provider_wizard = create_provider_wizard("custom")
                    rerender()
                    return
                try:
                    candidate = provider_runtime(args.runtime or {"model": "mock"}, option.value)
                    refresh_model_catalog(candidate)
                    updated = create_settings_picker(candidate, "model", return_input=picker.return_input)
                    updated.persist = picker.persist
                    state.settings_picker = updated
                except ValueError:
                    state.settings_picker = None
                    state.provider_wizard = create_provider_wizard(option.value)
                rerender()
                return
            model = option.value if picker.kind == "model" else args.runtime["model"]
            effort = (
                option.value
                if picker.kind == "effort"
                else (
                    args.runtime.get("reasoningEffort", "default")
                    if model == args.runtime["model"] and picker.provider == args.runtime.get("provider")
                    else "default"
                )
            )
            try:
                args.permissions.ensure_local_command_allowed(f"/{picker.kind} {option.value}")
                update_session_model_settings(
                    runtime=args.runtime,
                    model_adapter=args.model,
                    model=model,
                    effort=effort,
                    persist=picker.persist,
                    messages=args.messages,
                    context_manager=args.context_manager,
                    provider=picker.provider,
                )
            except (ValueError, OSError, RuntimeError) as error:
                picker.error = str(error)
            else:
                state.latest_usage = None
                _sync_model_settings_state(args, state)
                label = f"模型：{model}" if picker.kind == "model" else f"思考强度：{option.label}（{option.value}）"
                scope = "已保存为新会话默认设置。" if picker.persist else "仅用于当前会话。"
                _push_transcript_entry(state, kind="assistant", body=f"{label}。下一轮生效，{scope}")
                state.input = picker.return_input
                state.cursor_offset = len(state.input)
                state.settings_picker = None
    rerender()


def _handle_provider_wizard_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    wizard = state.provider_wizard
    action = wizard_event(wizard, event)
    if action == "cancel":
        state.provider_wizard = None
    elif action in {"probe", "save"}:
        try:
            args.permissions.ensure_local_command_allowed("/provider add")
            if action == "probe":
                wizard.candidate = probe_provider_setup(wizard.draft)
                wizard.move(5)
            else:
                if state.is_busy:
                    raise ValueError("请等待当前对话结束后再保存")
                runtime = args.runtime if args.runtime is not None else {"model": ""}
                save_provider_setup(runtime, wizard.draft, wizard.candidate)
                args.runtime = runtime
                # Bootstrap first-run mock fallback into a real adapter without dropping history.
                if isinstance(args.model, MockModelAdapter):
                    old_tools = args.tools
                    verification = snapshot_verification_state(old_tools, args.runtime)
                    args.tools = create_default_tool_registry(
                        args.cwd, runtime=runtime, cost_tracker=args.cost_tracker, trace_manager=args.trace_manager
                    )
                    args.model = AnthropicModelAdapter(runtime, args.tools)
                    restore_verification_state(args.tools, runtime, verification)
                    old_tools.dispose()
                args.messages[:] = [message for message in args.messages if message.get("role") != "assistant_thinking"]
                if args.context_manager is None:
                    args.context_manager = ContextManager(model=runtime["model"])
                apply_model_settings(runtime, runtime["model"], "default", context_manager=args.context_manager)
                args.context_manager.summarizer = args.model.summarize
                _sync_model_settings_state(args, state)
                _push_transcript_entry(
                    state, kind="assistant", body=f"已保存并启用 {runtime['providerName']}，模型：{runtime['model']}。"
                )
                wizard.draft.clear()
                wizard.candidate = None
                wizard.text, wizard.cursor = "", 0
                state.provider_wizard = None
        except (ValueError, OSError, RuntimeError) as error:
            wizard.error = str(error)
    rerender()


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


def _session_rows_for_picker(cwd: str) -> list[SessionMetadata]:
    return list_sessions(workspace=cwd)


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
    state.transcript = [_restore_transcript_entry(entry) for entry in session.transcript_entries]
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
    session = load_session(session_id)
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


def _get_contextual_help(state: ScreenState, args: TtyAppArgs) -> str | None:
    """Return a contextual help hint relevant to the current screen state."""
    # Idle state - show a random quick tip
    if not state.is_busy and not state.pending_approval:
        tips = [
            "💡 Tip: Use /skills to see available workflows",
            "💡 Tip: Try 'analyze this project' to get started",
            "💡 Tip: Use Tab to autocomplete commands",
            "💡 Tip: Type /help for all commands",
            "💡 Tip: Use Ctrl+R to search history",
        ]
        return random.choice(tips)

    # Tool running - show a cancel hint
    if state.is_busy and state.active_tool:
        return f"⏳ Running {state.active_tool}... Press Ctrl+C to cancel"

    # Permission approval pending
    if state.pending_approval:
        return "🔒 Permission required. Use arrow keys and Enter to choose"

    return None


# ---------------------------------------------------------------------------
# Tool summarization
# ---------------------------------------------------------------------------


def _truncate_for_display(text: str, max_len: int = 180) -> str:
    return text[:max_len] + "..." if len(text) > max_len else text


def _summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return _truncate_for_display(" ".join(tool_input.split()).strip())

    if isinstance(tool_input, dict):
        path = str(tool_input.get("path", "")).strip()
        path_part = f" path={path}" if path else ""

        if tool_name == "patch_file":
            replacements = tool_input.get("replacements")
            count = len(replacements) if isinstance(replacements, list) else 0
            return f"patch_file{path_part} replacements={count}"
        if tool_name == "edit_file":
            return f"edit_file{path_part}"
        if tool_name == "read_file":
            extras: list[str] = []
            if tool_input.get("offset") is not None:
                extras.append(f"offset={tool_input['offset']}")
            if tool_input.get("limit") is not None:
                extras.append(f"limit={tool_input['limit']}")
            return f"read_file{path_part}{' ' + ' '.join(extras) if extras else ''}"
        if tool_name == "run_command":
            cmd = str(tool_input.get("command", "")).strip()
            args = tool_input.get("args")
            if isinstance(args, list):
                cmd = " ".join([cmd, *(str(arg) for arg in args)]).strip()
            return f"run_command{' ' + _truncate_for_display(cmd, 120) if cmd else ''}"
        if path:
            return f"{tool_name}{path_part}"

    try:
        return _truncate_for_display(str(tool_input))
    except Exception:
        return _truncate_for_display(repr(tool_input))


def _is_file_edit_tool(tool_name: str) -> bool:
    return tool_name in ("edit_file", "patch_file", "modify_file", "write_file")


def _extract_path_from_tool_input(tool_input: Any) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    value = tool_input.get("path")
    return value if isinstance(value, str) and value.strip() else None


# ---------------------------------------------------------------------------
# Scroll / history / slash
# ---------------------------------------------------------------------------


_HEADER_LINES_ESTIMATE = 10  # banner panel: top/title/divider + 5 body lines + bottom
_PROMPT_LINES_ESTIMATE = 7  # prompt panel: top border + title + divider + 3 body + bottom border
_FOOTER_LINES = 2  # status line plus optional contextual help
_GAPS = 4
_TRANSCRIPT_FRAME_LINES = 4  # top/bottom border + title + empty


def _get_transcript_body_lines(args: TtyAppArgs, state: ScreenState) -> int:
    _, rows = _get_terminal_size()
    rows = max(12, rows)
    # Use cached estimates instead of re-rendering header/prompt just to count lines
    chrome_overhead = _HEADER_LINES_ESTIMATE + _PROMPT_LINES_ESTIMATE + _FOOTER_LINES + _GAPS + _TRANSCRIPT_FRAME_LINES
    return max(1, rows - chrome_overhead)


def _get_stream_max_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    """Compute max scroll offset using the stream renderer's actual line counts."""
    if state.transcript_view_height > 0:
        return max(0, state.transcript_total_lines - state.transcript_view_height)
    _, rows = _get_terminal_size()
    rows = max(10, rows)
    # Reserve space for input (2 lines), slash menu if visible, separator, footer
    input_height = 2
    visible_commands = _get_visible_commands(state.input, args.cwd)
    if visible_commands and state.input:
        input_height += len(visible_commands) + 3
    reserved = input_height + 3
    transcript_height = max(1, rows - reserved)
    return max(0, state.transcript_total_lines - transcript_height)


def _get_max_transcript_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    return get_transcript_max_scroll_offset(state.transcript, _get_transcript_body_lines(args, state))


def _scroll_transcript_by(args: TtyAppArgs, state: ScreenState, delta: int) -> bool:
    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = _get_stream_max_scroll_offset(args, state)
    next_offset = max(0, min(max_offset, state.transcript_scroll_offset + delta))
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    return True


def _jump_transcript_to_edge(args: TtyAppArgs, state: ScreenState, target: str) -> bool:
    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = _get_stream_max_scroll_offset(args, state)
    next_offset = max_offset if target == "top" else 0
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = target == "top"
    return True


def _reset_scroll_if_needed(state: ScreenState) -> None:
    """Reset scroll to bottom only if user has not manually scrolled away."""
    if not state.user_scrolled_away:
        state.transcript_scroll_offset = 0


def _scroll_pending_approval_by(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or (not pending.details_expanded and pending.request.get("kind") not in {"command", "plan"}):
        return False
    max_offset = get_permission_prompt_max_scroll_offset(pending.request, expanded=True)
    next_offset = max(0, min(max_offset, pending.details_scroll_offset + delta))
    if next_offset == pending.details_scroll_offset:
        return False
    pending.details_scroll_offset = next_offset
    return True


def _toggle_pending_approval_expand(state: ScreenState) -> bool:
    pending = state.pending_approval
    if not pending or not pending.request.get("details") or pending.request.get("kind") in {"command", "plan"}:
        return False
    pending.details_expanded = not pending.details_expanded
    pending.details_scroll_offset = 0
    return True


def _move_pending_approval_selection(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or pending.feedback_mode:
        return False
    total = len(pending.request.get("choices", []))
    if total <= 0:
        return False
    pending.selected_choice_index = (pending.selected_choice_index + delta + total) % total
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
    commands = get_slash_commands(cwd)
    if input_text == "/":
        return commands
    has_space = any(char.isspace() for char in input_text)
    matches = {cmd.usage for cmd in commands if cmd.usage.startswith(input_text) and not (cmd.is_prompt and has_space)}
    return [cmd for cmd in commands if cmd.usage in matches]


# ---------------------------------------------------------------------------
# Rendering -- cached header & footer
# ---------------------------------------------------------------------------

# Banner cache: the banner rarely changes (only when cwd, model, or stats change).
_banner_cache: dict[str, tuple[tuple, str]] = {"key": ((), "")}


def _render_header_panel(args: TtyAppArgs, state: ScreenState) -> str:
    """Render the top banner panel with model info, cwd, and session stats.

    The result is cached to avoid re-rendering when stats haven't changed.
    """
    stats = _get_session_stats(args, state)
    cache_key = (
        args.cwd,
        id(args.runtime),
        stats.get("transcriptCount"),
        stats.get("messageCount"),
        stats.get("skillCount"),
        stats.get("mcpCount"),
        _cached_terminal_size(),
    )
    cached = _banner_cache.get("key")
    if cached and cached[0] == cache_key:
        return cached[1]
    result = render_banner(
        args.runtime,
        args.cwd,
        args.permissions.get_summary(),
        stats,
    )
    _banner_cache["key"] = (cache_key, result)
    return result


# Footer cache: only changes with status, tool/skill state, background tasks
_footer_cache: dict[str, tuple[tuple, str]] = {"key": ((), "")}


def _render_footer_cached(
    status: str | None,
    tools_enabled: bool,
    skills_enabled: bool,
    background_tasks: list[dict[str, Any]],
    mode: str = "auto",
    plan: bool = False,
) -> str:
    """Render the bottom status bar with caching to reduce flicker.

    Shows current operation status, tool/skill availability, and background tasks.
    """
    cache_key = (
        status,
        tools_enabled,
        skills_enabled,
        len(background_tasks),
        mode,
        plan,
        _cached_terminal_size(),
    )
    cached = _footer_cache.get("key")
    if cached and cached[0] == cache_key:
        return cached[1]
    result = render_footer_bar(status, tools_enabled, skills_enabled, background_tasks, mode, plan)
    _footer_cache["key"] = (cache_key, result)
    return result


def _render_prompt_panel(state: ScreenState, cwd: str | None = None) -> str:
    commands = _get_visible_commands(state.input, cwd)
    cols, _ = _get_terminal_size()
    prompt_body = render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 4))
    pending_image_count = len(getattr(state, "pending_images", []))
    if pending_image_count:
        prompt_body += f"\n  [图片 ×{pending_image_count}] · Ctrl+G 删除最近一张"
    if commands:
        prompt_body += "\n" + render_slash_menu(
            commands,
            min(state.selected_slash_index, len(commands) - 1),
        )
    return render_panel("prompt", prompt_body)


def _truncate_frame_lines(lines: list[str], cols: int, rows: int) -> list[str]:
    visible = lines[: max(1, rows)]
    return [truncate_plain(line, max(1, cols)) for line in visible]


def _visible_width(text: str) -> int:
    return string_display_width(text)


def _pad_visible(text: str, cols: int) -> str:
    return pad_plain(text, cols)


def _center_line(text: str, cols: int) -> str:
    pad = max(0, (cols - string_display_width(text)) // 2)
    return " " * pad + text


def _paint_line(text: str, cols: int, bg: str) -> str:
    painted = text.replace(RESET, RESET + bg) if RESET else text
    return bg + pad_plain(truncate_plain(painted, cols), cols) + RESET


def _black_line(text: str, cols: int) -> str:
    return _paint_line(text, cols, "\u001b[48;5;16m")


def _left_rule_block(lines: list[str], cols: int, color: str, fill: str | None = None) -> list[str]:
    width = max(1, cols - 4)
    result: list[str] = []
    for raw in lines or [""]:
        text = truncate_plain(raw, width)
        if fill:
            result.append(f"{color}|{RESET}{fill} {truncate_plain(pad_plain(text, width), width)} {RESET}")
        else:
            result.append(f"{color}|{RESET} {text}")
    return result


def _render_home_input_card(state: ScreenState, model: str, provider: str, cols: int) -> list[str]:
    """Claude-style: clean input without card background."""
    offset = max(0, min(state.cursor_offset, len(state.input)))
    before = state.input[:offset]
    current = state.input[offset] if offset < len(state.input) else " "
    after = state.input[offset + 1 :]
    placeholder = f"{DIM}Ask anything...{RESET}" if not state.input else ""
    prompt = f"{before}{HIGHLIGHT_BG}{BRIGHT_WHITE}{current}{RESET}{after}{placeholder}"
    return [
        f"  {ACCENT}>{RESET} {prompt}",
        f"  {SUBTLE}{model}{RESET}",
    ]


def _style_path(raw_path: str, max_width: int, leaf_color: str = TEXT) -> str:
    display_path = truncate_path_middle(raw_path, max(1, max_width))
    sep_idx = max(display_path.rfind("/"), display_path.rfind("\\"))
    if sep_idx >= 0 and sep_idx + 1 < len(display_path):
        parent = display_path[: sep_idx + 1]
        leaf = display_path[sep_idx + 1 :]
        return f"{SUBTLE}{parent}{RESET}{leaf_color}{leaf}{RESET}"
    return f"{leaf_color}{display_path}{RESET}"


def _render_home_brand(
    cols: int, rows: int, model: str = "", effort: str = "", folder: str = "", cwd: str = ""
) -> list[str]:
    """Render a side-by-side PepsiCode hero aligned with the pixel terminal identity."""
    if rows >= 16 and cols >= 54:
        mark = terminal_mark()
        dir_text = (
            _style_path(cwd, max(12, cols - 20), leaf_color=CYAN)
            if cwd
            else (f"{CYAN}{folder}{RESET}" if folder else "")
        )
        right: list[str] = [
            f"{BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}  {SUBTLE}{DISPLAY_VERSION}{RESET}",
            f"{SUBTLE}本地终端编程代理{RESET}",
            "",
            (f"{TEXT_FAINT}模型{RESET}  {TEXT}{model}{RESET}" + (f"  {SUBTLE}· {effort}{RESET}" if effort else ""))
            if model
            else f"{TEXT_FAINT}终端编程搭档{RESET}",
            f"{TEXT_FAINT}目录{RESET}  {dir_text}" if dir_text else "",
        ]
        hero: list[str] = []
        for idx, mark_row in enumerate(mark):
            mark_color = BRAND_LIME_DIM if idx == 0 else BRAND_LIME
            styled_mark = f"{mark_color}{mark_row}{RESET}"
            right_line = right[idx] if idx < len(right) else ""
            if right_line:
                hero.append(f"{styled_mark}   {right_line}")
            else:
                hero.append(styled_mark)
        return hero

    lines = [f"{BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}  {SUBTLE}{DISPLAY_VERSION}{RESET}"]
    if rows >= 10:
        lines.append(f"{SUBTLE}本地终端编程代理{RESET}")
    return lines


def _permission_mode_label(args: TtyAppArgs) -> str:
    permissions = getattr(args, "permissions", None)
    mode = getattr(getattr(permissions, "access_mode", None), "value", "auto")
    risk = " 高风险" if mode in {"full_access", "trust_commands"} else ""
    plan = getattr(permissions, "is_plan_mode", False)
    color = YELLOW if mode in {"trust_commands", "full_access"} else SUBTLE
    label_color = BRIGHT_CYAN if plan else ACCENT
    return f"{label_color}{BOLD}{'PLAN ' if plan else 'BUILD'}{RESET} {color}{mode}{risk}{RESET}"


def _composer_border_color(args: TtyAppArgs, state: ScreenState) -> str:
    permissions = getattr(args, "permissions", None)
    if getattr(state, "is_busy", False):
        return BRAND_LIME_DIM
    if getattr(permissions, "is_plan_mode", False):
        return PLAN_ACCENT
    mode = getattr(getattr(permissions, "access_mode", None), "value", "auto")
    if mode in {"full_access", "trust_commands"}:
        return YELLOW
    return BORDER


_BUSY_SPINNER_INTERVAL = 0.1


def _busy_phase_label(state: ScreenState) -> str:
    """Return ``Thinking…`` while reasoning/awaiting model output, or ``Working…`` while streaming text or running tools."""
    if getattr(state, "thinking_entry_id", None) is not None:
        return "Thinking…"
    if (
        getattr(state, "active_tool", None) is not None
        or getattr(state, "active_tool_count", 0) > 0
        or getattr(state, "streaming_entry_id", None) is not None
    ):
        return "Working…"
    return "Thinking…"


def _tick_busy_spinner(state: ScreenState, now: float) -> bool:
    """Advance the busy spinner frame on a fixed timer independent of token output."""
    if not state.is_busy or state.pending_approval is not None:
        return False
    if state._spinner_last_tick_at > 0.0 and now - state._spinner_last_tick_at < _BUSY_SPINNER_INTERVAL:
        return False
    state._spinner_last_tick_at = now
    state._animation_frame += 1
    return True


def _render_composer_block(
    args: TtyAppArgs,
    state: ScreenState,
    cols: int,
    rows: int,
    block_width: int,
    *,
    busy_hints: bool = False,
) -> list[str]:
    """Render the shared composer box (with compact hairline fallback on tiny terminals)."""
    use_box = rows >= 11 and cols >= 36 and block_width >= 20
    prompt_width = max(4, block_width - 4) if use_box else block_width
    state.composer_prompt_width = prompt_width
    pending_image_count = len(getattr(state, "pending_images", []))
    is_busy = getattr(state, "is_busy", False)
    spin = spinner_char(getattr(state, "_animation_frame", 0))
    phase_label = _busy_phase_label(state) if is_busy else ""

    if use_box:
        max_input_lines = max(1, min(6, (rows - 6) // 3))
        prompt_lines, state.composer_scroll_row, cursor_row, total_rows = render_multiline_input(
            state.input,
            state.cursor_offset,
            width=prompt_width,
            max_lines=max_input_lines,
            scroll_row=state.composer_scroll_row,
        )
        body = list(prompt_lines)
        if pending_image_count:
            body.append(f" {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")
        top_title = f"{BRAND_LIME}{spin}{RESET} {YELLOW}{BOLD}{phase_label}{RESET}" if is_busy else ""
        if is_busy:
            top_right = f"{SUBTLE}Ctrl+C stop{RESET}"
        elif total_rows > len(prompt_lines):
            top_right = f"{SUBTLE}第 {cursor_row + 1}/{total_rows} 行{RESET}"
        else:
            top_right = ""
        lines = render_box(
            body,
            block_width,
            title=top_title,
            right_title=top_right,
            border_color=_composer_border_color(args, state),
        )
        if busy_hints and is_busy:
            queued = len(getattr(state, "pending_inputs", []))
            lines.append(
                f"{SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}"
            )
        return lines

    state.composer_scroll_row = 0
    prompt_line = render_input_prompt(state.input, state.cursor_offset, width=prompt_width)
    lines = [f"{BORDER}{'─' * block_width}{RESET}", prompt_line]
    if pending_image_count:
        lines.append(f"  {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")
    if busy_hints and is_busy:
        lines.append(f"  {BRAND_LIME}{spin}{RESET} {YELLOW}{phase_label}{RESET}")
        queued = len(getattr(state, "pending_inputs", []))
        lines.append(f"  {SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}")
    return lines


def _screen_trace_view(state: ScreenState) -> dict | None:
    session = state.session
    state.trace_refresh_deferred = False
    if session is None:
        state.trace_cache_summary = None
        return None
    traces = session.agent_traces
    if not session._tree_lock.acquire(blocking=False):
        # Session writes hold this lock through disk I/O. Keep painting the
        # last consistent trace until the writer has released it.
        state.trace_refresh_deferred = True
        cached = state.trace_cache_view
        if state.trace_cache_key and state.trace_cache_key[0] == session.session_id and cached:
            return cached if cached["records"] or cached["persistence_error"] else None
        state.trace_cache_summary = None
        return None
    try:
        control = session.task_control
        if not (traces.has_records() or traces.persistence_error or control.get("orchestration")):
            state.trace_cache_key = None
            state.trace_cache_view = None
            state.trace_cache_summary = None
            return None
        key = (
            session.session_id,
            id(traces),
            traces.sequence,
            traces.persistence_error,
            (session.tree or {}).get("leaf_id"),
            control.get("task"),
            control.get("questions"),
            (control.get("orchestration") or {}).get("work"),
            (session.execution_state or {}).get("unknown_trace_ids"),
        )
        if state.trace_cache_key != key:
            view = session_trace_view(session, limit=128, live_first=True)
            state.trace_cache_view = view
            state.trace_cache_key = deepcopy(key)
            # The status line uses recent activity order while the sidebar
            # keeps executing workers visible ahead of completed ones.
            recent = sorted(view["records"], key=lambda row: (not row["historical"], row["started_at"]), reverse=True)
            agent = next((row for row in recent[:4] if not row["historical"] and row["activities"]), None)
            state.trace_cache_summary = f"{agent['name']} ? {agent['activities'][-1]['summary']}" if agent else None
    finally:
        session._tree_lock.release()
    view = state.trace_cache_view
    return view if view and (view["records"] or view["persistence_error"]) else None


def _active_subagent_summary(state: ScreenState) -> str | None:
    if state.is_busy and state.session and state.session.agent_traces.has_records():
        return state.trace_cache_summary
    return None


def _composer_status_lines(
    args: TtyAppArgs,
    state: ScreenState,
    model: str,
    cols: int,
    *,
    show_context_meta: bool = True,
) -> list[str]:
    """Keep the active mode prominent and avoid duplicating top-bar metadata."""
    width = max(1, cols - 4)
    mode = _permission_mode_label(args)
    subagent = _active_subagent_summary(state)
    hint = "Tab 切换"

    if not show_context_meta:
        if state.exit_requested_at is not None:
            return ["  " + truncate_plain(f"{YELLOW}Press Ctrl+C again to exit{RESET}", width)]
        left_base = mode + (f" {SUBTLE}· {subagent}{RESET}" if subagent else "")
        left_with_hint = f"{left_base} {SUBTLE}· {hint}{RESET}" if not state.is_busy else left_base

        if state.selection_notice:
            right = f"{ACCENT}{truncate_plain(state.selection_notice, width)}{RESET}"
        else:
            usage_budget = max(18, width - string_display_width(mode) - 2)
            right = _render_usage_status(args, state, usage_budget)
            if not right and not state.is_busy and not state.transcript:
                multiline_hint = "Shift+Enter / Alt+Enter 换行"
                if string_display_width(left_with_hint) + 2 + string_display_width(multiline_hint) <= width:
                    right = f"{TEXT_FAINT}{multiline_hint}{RESET}"

        for candidate_left in (left_with_hint, left_base):
            right_w = string_display_width(right) if right else 0
            need = string_display_width(candidate_left) + (2 + right_w if right else 0)
            if need <= width:
                if not right:
                    return ["  " + truncate_plain(candidate_left, width)]
                gap = width - string_display_width(candidate_left) - right_w
                return ["  " + truncate_plain(f"{candidate_left}{' ' * gap}{right}", width)]

        if right:
            fallback_left = left_with_hint if string_display_width(left_with_hint) <= width else left_base
            return [
                "  " + truncate_plain(fallback_left, width),
                "  " + truncate_plain(right, width),
            ]
        return ["  " + truncate_plain(left_base, width)]

    remaining = width - string_display_width(mode) - 3
    first = mode
    if remaining > 0:
        first += f" {SUBTLE}· {truncate_plain(model, remaining)}{RESET}"
    if subagent:
        first += f" {SUBTLE}· {subagent}{RESET}"
    if not state.is_busy and string_display_width(first) + string_display_width(hint) + 3 <= width:
        first += f" {SUBTLE}· {hint}{RESET}"

    if state.exit_requested_at is not None:
        second = f"{YELLOW}Press Ctrl+C again to exit{RESET}"
    elif state.selection_notice:
        second = f"{ACCENT}{truncate_plain(state.selection_notice, width)}{RESET}"
    else:
        raw_path = str(args.cwd)
        if string_display_width(raw_path) > width // 2:
            raw_path = Path(args.cwd).name or raw_path
        path_styled = _style_path(raw_path, width, leaf_color=TEXT)
        path_w = string_display_width(path_styled)
        free = width - path_w - 2
        second = path_styled
        if free >= 18:
            usage = _render_usage_status(args, state, free)
            if usage:
                second += " " * max(2, width - path_w - string_display_width(usage)) + usage
    return ["  " + truncate_plain(first, width), "  " + truncate_plain(second, width)]


def _home_sharks_enabled(args: TtyAppArgs, state: ScreenState) -> bool:
    return (
        os.environ.get("PEPSI_CODE_SHARKS", "1").lower() not in {"0", "false", "off"}
        and not state.transcript
        and not state.is_busy
        and not any(message.get("role") == "user" for message in getattr(args, "messages", []))
        and not state.input.lstrip().startswith("/")
        and state.pending_approval is None
        and state.provider_wizard is None
        and state.command_picker is None
        and state.settings_picker is None
        and state.resume_picker_sessions is None
        and state.exit_requested_at is None
    )


def _home_sharks_animating(args: TtyAppArgs, state: ScreenState) -> bool:
    return (
        state.home_sharks_visible
        and _home_sharks_enabled(args, state)
        and not state.selection_dragging
        and getattr(state.frame_renderer, "selection", None) is None
    )


def _home_sharks_tick_due(args: TtyAppArgs, state: ScreenState, now: float) -> bool:
    return _home_sharks_animating(args, state) and state.home_sharks.due(now)


def _render_home_screen(args: TtyAppArgs, state: ScreenState, cols: int, rows: int) -> None:
    """Fill the viewport with welcome content above a bottom-anchored composer."""
    runtime = args.runtime or {}
    model_name = model_display_name(runtime) if runtime else "unknown"
    effort = runtime.get("reasoningEffort", "default")
    model = f"{model_name} · {effort}"
    folder_name = Path(args.cwd).name or str(args.cwd)
    visible_commands = _get_visible_commands(state.input, args.cwd)
    block_width = max(4, cols - 4)
    margin = "  "
    hero_has_meta = rows >= 16 and cols >= 54
    content = _render_home_brand(cols, rows, model=model_name, effort=effort, folder=folder_name, cwd=str(args.cwd))
    if rows < 10:
        content = content[:1]
    if rows >= 20 and not state.input.startswith("/"):
        content += [
            "",
            f"{BRIGHT_WHITE}{BOLD}快速开始{RESET}  {SUBTLE}输入需求，或使用常用命令{RESET}",
            f"{BRAND_LIME}·{RESET} {TEXT}/provider{RESET} {SUBTLE}配置模型{RESET}  {BRAND_LIME}·{RESET} {TEXT}/resume{RESET} {SUBTLE}继续对话{RESET}  {BRAND_LIME}·{RESET} {TEXT}/help{RESET} {SUBTLE}全部命令{RESET}",
        ]
    composer = _render_composer_block(args, state, cols, rows, block_width)
    status_lines = _composer_status_lines(args, state, model, cols, show_context_meta=not hero_has_meta)
    menu: list[str] = []
    if visible_commands and state.input:
        # Expand upward so opening/filtering the menu does not move the input.
        menu = render_slash_menu(
            visible_commands,
            min(state.selected_slash_index, len(visible_commands) - 1),
            max_rows=max(1, min(10, rows - len(composer) - len(status_lines))),
            width=block_width,
        ).splitlines()
    welcome_height = max(0, rows - len(composer) - len(menu) - len(status_lines))
    frame = [margin + line for line in content[:welcome_height]]
    frame += [""] * (welcome_height - len(frame))
    frame += [margin + line for line in menu + composer]
    frame += status_lines
    frame = _truncate_frame_lines(frame, cols, rows)
    state.scrollbar_rect = None
    state.transcript_window_rows = []
    state.transcript_rendered_lines = []
    state.transcript_selection = None
    state.frame_renderer.row_highlights = None
    state.home_sharks_visible = False
    protected = set(range(welcome_height, rows))
    state.home_foreground = (frame, cols, rows, protected)
    _draw_home_foreground(state, animate=_home_sharks_enabled(args, state))


def _draw_home_foreground(state: ScreenState, *, animate: bool = True) -> None:
    if state.home_foreground is None:
        return
    frame, cols, rows, protected = state.home_foreground
    # FrameRenderer reserves the final column to prevent terminal autowrap.
    ocean_width = max(1, cols - 1)
    if animate and can_render(ocean_width, rows):
        now = _ui_clock()
        if state.selection_dragging or getattr(state.frame_renderer, "selection", None) is not None:
            now = state.home_sharks.last_frame_at if state.home_sharks.last_frame_at is not None else now
        frame = state.home_sharks.compose(frame, ocean_width, rows, now, protected)
        state.home_sharks_visible = True
    state.frame_renderer.draw(frame, cols, rows)


def _render_usage_status(args: TtyAppArgs, state: ScreenState, width: int) -> str:
    manager = getattr(args, "context_manager", None)
    messages = getattr(args, "messages", [])
    has_user_turn = any(m.get("role") == "user" for m in messages) or any(
        entry.kind == "user" for entry in state.transcript
    )
    has_actual_tokens = manager is not None and (
        getattr(manager, "actual_input_tokens", 0) > 0 or getattr(manager, "actual_output_tokens", 0) > 0
    )
    if state.latest_usage is None and not state.is_busy and not has_user_turn and not has_actual_tokens:
        return ""
    key = (id(state.latest_usage),)
    if manager is not None:
        key += (
            len(manager.messages if state.is_busy else messages),
            id(manager.messages if state.is_busy else messages),
            manager.actual_input_tokens,
            manager.actual_output_tokens,
            manager.context_window,
            manager.context_window_is_estimate,
        )
    # Streaming text repaints at 30fps; only rescan the context when its
    # messages, provider counts, or model capacity actually change.
    if state.usage_stats is None or state.usage_stats_key != key:
        if manager is not None and not state.is_busy:
            manager.messages = list(messages)
        state.usage_stats = usage_snapshot(manager, state.latest_usage)
        state.usage_stats_key = key
    snapshot = state.usage_stats
    rate = snapshot.get("cache_hit_percentage")
    context = snapshot.get("context")

    parts: list[str] = []
    if rate is not None:
        cache_txt = f"缓存命中 {rate:.1f}%"
        if snapshot.get("cache_read") is not None and snapshot.get("input_total") is not None:
            cache_txt += f"（{snapshot['cache_read']:,}/{snapshot['input_total']:,}）"
        parts.append(cache_txt)
    if context and context.get("max_tokens"):
        prefix = "约" if context.get("is_estimate") or context.get("window_is_estimate") else ""
        parts.append(f"上下文 {prefix}{context['usage_percentage']:.1f}%")
    if not parts:
        return ""

    label = " · ".join(parts)
    if string_display_width(label) > width:
        compact_parts: list[str] = []
        if rate is not None:
            compact_parts.append(f"Cache {rate:.0f}%")
        if context and context.get("max_tokens"):
            estimated = "~" if context["is_estimate"] or context["window_is_estimate"] else ""
            compact_parts.append(f"Ctx {estimated}{context['usage_percentage']:.0f}%")
        return f"{SUBTLE}{truncate_plain(' · '.join(compact_parts), width)}{RESET}"
    styled = f"{SUBTLE}{label}{RESET}"
    if context and context.get("max_tokens") and string_display_width(label) + 8 <= width:
        bar = render_progress_bar(context["usage_percentage"], width=6)
        styled = f"{styled}  {bar}"
    return truncate_plain(styled, width)


def _render_resume_picker_lines(
    sessions: list[SessionMetadata],
    selected_index: int,
    cols: int,
    rows: int,
) -> list[str]:
    width = min(max(8, cols - 2), 84)
    compact = rows < 12 or width < 32
    content_w = max(4, width - 4) if width >= 10 else width
    header_rows: list[str] = []
    if not compact:
        header_rows = [
            f"{SUBTLE}选择一个本地保存的会话继续，或按 d 删除旧会话{RESET}",
            render_divider(content_w),
        ]
    overhead = (2 if width >= 10 else 0) + len(header_rows)
    visible_rows = max(1, (rows - overhead) // 2)
    selected_index = max(0, min(selected_index, len(sessions) - 1))
    start = max(0, min(selected_index - visible_rows // 2, max(0, len(sessions) - visible_rows)))
    end = min(len(sessions), start + visible_rows)

    body = list(header_rows)
    for index in range(start, end):
        session = sessions[index]
        selected = index == selected_index
        updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.updated_at))
        first = " ".join("".join(c if c.isprintable() else " " for c in session.first_message).split())
        title_budget = max(4, content_w - 2)
        title = truncate_plain(first or "（待恢复的会话状态）", title_budget)
        if selected:
            row_txt = f"{ACCENT}{BOLD}>{RESET} {BRIGHT_WHITE}{BOLD}{title}{RESET}"
            body.append(paint_row(truncate_plain(row_txt, content_w), content_w, HIGHLIGHT_BG))
        else:
            body.append(f"  {TEXT}{title}{RESET}")
        body.append(f"  {SUBTLE}{updated} · {session.message_count} 条消息{RESET}")

    counter = f"{selected_index + 1}/{len(sessions)}" if sessions else "0/0"
    boxed = render_box(
        body,
        width,
        title=f"{BRAND_LIME}◆ {BOLD}选择要继续的对话{RESET}",
        right_title=f"{SUBTLE}{counter}{RESET}",
        footer=f"{SUBTLE}↑/↓ 选择 · Enter 继续 · d 删除 · Esc 取消{RESET}",
        border_color=BORDER,
    )
    if len(boxed) > rows:
        return [truncate_plain(line, max(1, cols - 1)) for line in boxed[:rows]]
    return center_box_frame(boxed, cols, rows)


def _render_stream_input(state: ScreenState, cols: int, visible_commands: list | None = None) -> list[str]:
    """Render the stream input prompt line with optional image, slash, and busy hints."""
    prompt = " " + render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 2))

    lines = [prompt]
    pending_image_count = len(getattr(state, "pending_images", []))
    if pending_image_count:
        lines.append(f"  {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")

    # Slash command hints
    if visible_commands:
        if state.input == "/":
            lines.append(f"  {SUBTLE}Type to filter, arrows to navigate, Tab to autocomplete{RESET}")
        elif state.input.startswith("/"):
            count = len(visible_commands)
            lines.append(f"  {SUBTLE}{count} matching command{'s' if count != 1 else ''}{RESET}")

    # Status / thinking indicator
    if getattr(state, "is_busy", False):
        spin = spinner_char(getattr(state, "_animation_frame", 0))
        lines.append(f"  {BRAND_LIME}{spin}{RESET} {YELLOW}{_busy_phase_label(state)}{RESET}")
        queued = len(getattr(state, "pending_inputs", []))
        lines.append(f"  {SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}")
    return lines


def _render_stream_transcript(
    entries: list[TranscriptEntry], scroll_offset: int, height: int, cols: int
) -> tuple[list[str], int]:
    """Claude-style: simple left rules, no backgrounds.

    Returns (visible_window_lines, total_rendered_lines).
    """
    if not entries:
        return ([f"{SUBTLE}Type a message to get started.{RESET}"][:height], 0)
    rendered = _build_stream_transcript_lines(entries, cols)
    return (_window_stream_transcript(rendered, scroll_offset, height), len(rendered))


def _finished_activity_groups(
    entries: list[TranscriptEntry], streaming_entry_id: int | None = None
) -> dict[int, list[TranscriptEntry]]:
    """Runs of progress/thinking/tool entries whose turn has already produced its answer.

    Keyed by the first entry id of each run, in transcript order. A run that is
    still streaming or has a tool running stays open so live work is visible.
    """
    groups: dict[int, list[TranscriptEntry]] = {}
    run: list[TranscriptEntry] = []
    for entry in entries:
        if entry.kind in ("progress", "thinking", "tool"):
            run.append(entry)
            continue
        answered = entry.kind == "assistant" and entry.id != streaming_entry_id
        if run and answered and all(item.status != "running" for item in run):
            groups[run[0].id] = run
        run = []
    return groups


def _render_user_turn(entry: TranscriptEntry, cols: int) -> list[str]:
    """Draw a user turn as a raised card with a continuous lime left accent stripe."""
    width = max(8, cols - 1)
    body_width = max(2, width - 5)
    rows = [paint_row(f"{BRAND_LIME}▎{RESET}", width, USER_BG)]
    for raw in (entry.body or "").splitlines() or [""]:
        for part in wrap_text(raw, body_width).split("\n") or [""]:
            line = f"{BRAND_LIME}▎{RESET}  {part}" if part else f"{BRAND_LIME}▎{RESET}"
            rows.append(paint_row(line, width, USER_BG))
    rows.append(paint_row(f"{BRAND_LIME}▎{RESET}", width, USER_BG))
    return rows


def _render_activity_header(group: list[TranscriptEntry], expanded: bool, cols: int) -> str:
    tools = sum(entry.kind == "tool" for entry in group)
    thoughts = len(group) - tools
    failed = sum(entry.status == "error" for entry in group)
    parts = []
    if tools:
        parts.append(f"{tools} tool{'s' if tools != 1 else ''}")
    if thoughts:
        parts.append(f"{thoughts} thought{'s' if thoughts != 1 else ''}")
    summary = f" {TEXT_FAINT}·{RESET} ".join(f"{SUBTLE}{part}{RESET}" for part in parts)
    if failed:
        summary += f" {TEXT_FAINT}·{RESET} {BRIGHT_RED}{failed} failed{RESET}"
    arrow = "▾" if expanded else "▸"
    hint = f"click/ctrl+o to {'collapse' if expanded else 'expand'}"
    line = f"  {BRAND_LIME}{arrow}{RESET} {BRIGHT_WHITE}{BOLD}Activity{RESET}  {summary}  {TEXT_FAINT}{hint}{RESET}"
    return truncate_plain(line, cols)


def _build_stream_transcript_lines(
    entries: list[TranscriptEntry],
    cols: int,
    *,
    expanded_groups: set[int] | frozenset[int] = frozenset(),
    streaming_entry_id: int | None = None,
    header_lines: dict[int, int] | None = None,
) -> list[str]:
    """Render the stream transcript; ``header_lines`` collects line index -> group id."""
    rendered: list[str] = []
    for group_id, block in _stream_transcript_blocks(entries, cols, expanded_groups, streaming_entry_id):
        if group_id is not None and header_lines is not None:
            header_lines[len(rendered)] = group_id
        rendered.extend(block)
    return rendered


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


def _layout_stream_transcript(state: ScreenState, cols: int, *, row_limit: int | None = None) -> _StreamLayout | None:
    layout = _StreamLayout()
    total = 0
    for group_id, block in _stream_transcript_blocks(
        state.transcript, cols, state.expanded_activity_groups, state.streaming_entry_id
    ):
        if group_id is not None:
            layout.headers[total] = group_id
        if block:
            total += len(block)
            if row_limit is not None and total > row_limit:
                return None
            layout.blocks.append(block)
            layout.ends.append(total)
    return layout


def _streaming_fence_overflows(state: ScreenState, height: int) -> bool:
    """A leading code fence occupies at least one row per source line at any width."""
    if state.streaming_entry_id is None:
        return False
    entry = _stream_entry(state, state.streaming_entry_id)
    if entry is None or entry.kind != "assistant":
        return False
    content, _ = parse_assistant_text(entry.body)
    if not content.startswith("```"):
        return False
    close = content.find("\n```")
    code_rows = content.count("\n", 0, close if close >= 0 else len(content)) + 1
    return code_rows > height


def _stream_transcript_blocks(
    entries: list[TranscriptEntry],
    cols: int,
    expanded_groups: set[int] | frozenset[int],
    streaming_entry_id: int | None,
) -> Iterator[tuple[int | None, list[str]]]:
    def is_activity(entry: TranscriptEntry) -> bool:
        return entry.kind in ("progress", "thinking", "tool")

    # Fold runs with one entry of lookahead. The full-width overflow probe can
    # then stop at one screen without walking all the later activity groups.
    run: list[TranscriptEntry] = []
    for activity, items in groupby(entries, key=is_activity):
        if activity:
            run = list(items)
            continue
        for entry in items:
            if run:
                answered = entry.kind == "assistant" and entry.id != streaming_entry_id
                if answered and all(item.status != "running" for item in run):
                    group_id = run[0].id
                    expanded = group_id in expanded_groups
                    yield group_id, [_render_activity_header(run, expanded, cols), ""]
                    if expanded:
                        yield from ((None, _stream_entry_lines(item, cols, streaming_entry_id)) for item in run)
                else:
                    yield from ((None, _stream_entry_lines(item, cols, streaming_entry_id)) for item in run)
                run = []
            yield None, _stream_entry_lines(entry, cols, streaming_entry_id)
    yield from ((None, _stream_entry_lines(item, cols, streaming_entry_id)) for item in run)


def _stream_entry_lines(entry: TranscriptEntry, cols: int, streaming_entry_id: int | None) -> list[str]:
    active = entry.id == streaming_entry_id or (entry.kind == "thinking" and entry.status == "running")
    render = _render_active_stream_entry if active else _render_cached_stream_entry
    return render(
        cols,
        entry.kind,
        entry.body,
        entry.toolName,
        entry.status,
        entry.collapsed,
        entry.collapsedSummary,
        entry.collapsePhase,
        entry.toolSummary,
    )


def _render_stream_entry(
    cols: int,
    kind: str,
    body: str,
    tool_name: str | None,
    status: str | None,
    collapsed: bool,
    summary: str | None,
    phase: int | None,
    tool_summary: str | None,
) -> list[str]:
    # Snapshot the render inputs so a cache key and its result describe the
    # same entry even when the background agent updates the live object.
    entry = TranscriptEntry(0, kind, body, tool_name, status, collapsed, summary, phase, tool_summary)
    rendered: list[str] = []
    if entry.kind == "user":
        rendered.extend(_render_user_turn(entry, cols))
        rendered.append("")
        return rendered

    if entry.kind == "assistant":
        if entry.status == "error":
            rendered.append(f"  {BRIGHT_RED}✖{RESET} {BRIGHT_RED}{BOLD}Error{RESET}")
        else:
            rendered.append(f"  {BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}")
        content, _ = parse_assistant_text(entry.body)
        width = max(2, cols - 4)
        for line in render_markdownish(content, width=width).splitlines() or [""]:
            if "\t" not in line and string_display_width(line) <= width:
                rendered.append(f"  {line}")
            else:
                rendered.extend(f"  {part}" for part in wrap_text(line, width).split("\n"))
        rendered.append("")
        return rendered

    if entry.kind == "progress":
        content, _ = parse_assistant_text(entry.body)
        body_lines = content.splitlines() or [""]
        for index, line in enumerate(body_lines):
            prefix = f"{ACCENT}{ICON_DOT}{RESET} " if index == 0 else "  "
            for part_index, part in enumerate(wrap_text(line, max(2, cols - 5)).split("\n")):
                marker = prefix if part_index == 0 else "  "
                rendered.append(f"  {marker}{SUBTLE}{part}{RESET}")
        rendered.append("")
        return rendered

    if entry.kind == "thinking":
        running = entry.status == "running"
        label = "Thinking…" if running else "Thought"
        rendered.append(f"  {ACCENT}✻{RESET} {SUBTLE}{ITALIC}{label}{RESET}")
        for line in (entry.body or "").splitlines() or [""]:
            rendered.extend(
                f"    {SUBTLE}{ITALIC}{part}{RESET}" for part in wrap_text(line, max(2, cols - 6)).split("\n")
            )
        rendered.append("")
        return rendered

    if entry.kind == "tool":
        rendered.extend(render_tool_activity(entry, cols))
        rendered.append("")

    return rendered


_render_cached_stream_entry = lru_cache(maxsize=4096)(_render_stream_entry)
_render_active_stream_entry = lru_cache(maxsize=4)(_render_stream_entry)


def _stream_window_rows(total: int, scroll_offset: int, height: int) -> list[int | None]:
    """Rendered-line index on each transcript row; None marks the scroll marker."""
    max_offset = max(0, total - height)
    offset = max(0, min(scroll_offset, max_offset))
    end = total - offset
    start = max(0, end - height)
    rows: list[int | None] = list(range(start, end))
    if offset > 0:
        rows.insert(0, None)
    return rows[: max(0, height)]


def _window_stream_transcript(rendered: list[str] | _StreamLayout, scroll_offset: int, height: int) -> list[str]:
    """The ``height`` rows ending ``scroll_offset`` rows above the bottom."""
    total = len(rendered)
    max_offset = max(0, total - height)
    offset = max(0, min(scroll_offset, max_offset))
    pct = int(offset / max_offset * 100) if max_offset > 0 else 0
    marker = f"  {BORDER}──{RESET} {SUBTLE}↑ {offset}/{max_offset} ({pct}%){RESET} {BORDER}──{RESET}"
    return [marker if index is None else rendered[index] for index in _stream_window_rows(total, offset, height)]


def _anchored_scroll_offset(total: int, height: int, line_index: int, row: int) -> int:
    """Scroll offset that shows ``line_index`` on screen ``row`` (as close as possible)."""
    # A scrolled-back view spends row 0 on the marker, shifting content down one.
    offset = total - height - (line_index - max(row, 1) + 1)
    return max(0, min(offset, max(0, total - height)))


def _toggle_activity_group(state: ScreenState, group_id: int, row: int | None = None) -> None:
    if group_id in state.expanded_activity_groups:
        state.expanded_activity_groups.discard(group_id)
    else:
        state.expanded_activity_groups.add(group_id)
    state.activity_anchor = (group_id, row) if row is not None else None


def _toggle_latest_activity_group(state: ScreenState) -> bool:
    with state.stream_lock:
        groups = _finished_activity_groups(state.transcript, state.streaming_entry_id)
    if not groups:
        return False
    group_id = list(groups)[-1]
    rows = [row for row, header in state.activity_header_rows.items() if header == group_id]
    _toggle_activity_group(state, group_id, rows[0] if rows else None)
    return True


def _render_stream_header(args: TtyAppArgs, state: ScreenState, cols: int) -> str:
    """Render a calm single-line top context bar for the conversation stream."""
    width = max(8, cols - 1)
    folder = Path(args.cwd).name or str(args.cwd)
    runtime = args.runtime or {}
    model = model_display_name(runtime) if runtime else "unknown"
    effort = runtime.get("reasoningEffort", "default")
    left = f"  {BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET} {TEXT_FAINT}·{RESET} {CYAN}{folder}{RESET}"
    right = f"{SUBTLE}{model} · {effort}{RESET} "
    right_budget = max(0, width - string_display_width(left) - 2)
    if string_display_width(right) > right_budget:
        right = truncate_plain(right, right_budget) if right_budget >= 8 else ""
    gap = max(1, width - string_display_width(left) - string_display_width(right))
    row = f"{left}{' ' * gap}{right}"
    return paint_row(truncate_plain(row, width), width, SURFACE_BG)


def _compute_scrollbar(total: int, height: int, scroll_offset: int) -> tuple[int, int]:
    """Return ``(thumb_top, thumb_height)`` for a vertical scrollbar track."""
    max_offset = max(1, total - height)
    thumb_height = max(1, min(height - 1, round(height * height / total))) if height > 1 else 1
    track_span = max(0, height - thumb_height)
    clamped = max(0, min(scroll_offset, max_offset))
    top_ratio = (max_offset - clamped) / max_offset
    thumb_top = round(top_ratio * track_span)
    return thumb_top, thumb_height


def _scrollbar_offset_from_y(
    sb_top: int,
    sb_height: int,
    thumb_height: int,
    drag_offset: int,
    max_offset: int,
    y: int,
) -> int:
    """Convert a screen Y coordinate into a transcript scroll offset."""
    if max_offset <= 0:
        return 0
    track_span = max(0, sb_height - thumb_height)
    if track_span <= 0:
        return 0
    new_thumb_top = max(0, min(track_span, (y - sb_top) - drag_offset))
    return round((1.0 - new_thumb_top / track_span) * max_offset)


def _project_transcript_highlights(
    state: ScreenState,
    window_rows: list[int | None],
    total: int,
    header_height: int,
) -> None:
    """Project document-space transcript selection onto visible screen row spans."""
    sel = state.transcript_selection
    if sel is None or sel.is_empty or total <= 0:
        state.frame_renderer.row_highlights = None
        return
    max_line = total - 1
    max_col = max(0, state.transcript_content_cols - 1)
    anchor = (max(0, min(sel.anchor[0], max_line)), max(0, min(sel.anchor[1], max_col)))
    focus = (max(0, min(sel.focus[0], max_line)), max(0, min(sel.focus[1], max_col)))
    state.transcript_selection = Selection(anchor=anchor, focus=focus)
    highlights: dict[int, tuple[int, int]] = {}
    for row_idx, line_idx in enumerate(window_rows):
        if line_idx is None:
            continue
        span = state.transcript_selection.columns_for_row(line_idx)
        if span is not None:
            end_col = min(span[1], state.transcript_content_cols)
            if span[0] < end_col:
                highlights[header_height + row_idx] = (span[0], end_col)
    state.frame_renderer.row_highlights = highlights
    state.frame_renderer.selection = None


def _render_stream_screen(args: TtyAppArgs, state: ScreenState) -> None:
    """Render the active conversation stream with rounded composer and optional sidebar."""
    state.trace_refresh_deferred = False
    cols, rows = _get_terminal_size()
    cols = max(8, cols)
    rows = max(8, rows)
    state.home_foreground = None
    # Repopulated below only when the transcript is actually on screen.
    state.activity_header_rows = {}
    state.agent_panel_start_col = None
    state.agent_panel_actions = {}
    state.home_sharks_visible = False
    state.scrollbar_rect = None
    state.transcript_window_rows = []
    state.frame_renderer.row_highlights = None
    if state.provider_wizard is not None:
        state.frame_renderer.draw(render_provider_wizard(state.provider_wizard, cols, rows), cols, rows)
        return
    if state.command_picker is not None:
        state.frame_renderer.draw(render_command_picker(state.command_picker, cols, rows), cols, rows)
        return
    if state.settings_picker is not None:
        state.frame_renderer.draw(render_settings_picker(state.settings_picker, cols, rows), cols, rows)
        return
    if state.resume_picker_sessions is not None:
        frame = _render_resume_picker_lines(
            state.resume_picker_sessions,
            state.resume_picker_index,
            cols,
            rows - 1,
        )
        footer = f"  {_permission_mode_label(args)}  {SUBTLE}{Path(args.cwd).name or args.cwd}{RESET}  {SUBTLE}{len(state.resume_picker_sessions)} saved sessions{RESET}"
        state.frame_renderer.draw(frame + [footer], cols, rows)
        return

    if not state.transcript:
        _render_home_screen(args, state, cols, rows)
        return

    model_name = (
        f"{model_display_name(args.runtime)} · {args.runtime.get('reasoningEffort', 'default')}"
        if args.runtime
        else "unknown"
    )
    block_width = max(4, cols - 4)
    margin = "  "

    pending = state.pending_approval
    menu_lines: list[str] = []
    if pending is not None:
        # Swap only the composer for the approval prompt; switching to a
        # different full-screen layout for every tool approval flashed.
        input_lines = render_permission_prompt(
            pending.request,
            expanded=pending.details_expanded,
            scroll_offset=pending.details_scroll_offset,
            selected_choice_index=pending.selected_choice_index,
            feedback_mode=pending.feedback_mode,
            feedback_input=pending.feedback_input,
        ).splitlines()
    else:
        visible_commands = _get_visible_commands(state.input, args.cwd)
        composer = _render_composer_block(args, state, cols, rows, block_width, busy_hints=True)
        if visible_commands and state.input:
            menu = render_slash_menu(
                visible_commands,
                min(state.selected_slash_index, len(visible_commands) - 1),
                max_rows=max(1, min(10, rows - len(composer) - 6)),
                width=block_width,
            )
            menu_lines = [margin + line for line in menu.splitlines()]
        input_lines = menu_lines + [margin + line for line in composer]

    agent_view = _screen_trace_view(state)
    has_top_header = rows >= 14
    status_lines = _composer_status_lines(args, state, model_name, cols, show_context_meta=not has_top_header)

    top_header = [_render_stream_header(args, state, cols)] if has_top_header else []
    header_height = len(top_header)
    reserved = header_height + len(input_lines) + len(status_lines)
    transcript_height = rows - reserved
    if transcript_height < 1:
        # A prompt taller than the screen keeps its bottom (the choices) visible.
        state.frame_renderer.draw(_truncate_frame_lines((input_lines + status_lines)[-rows:], cols, rows), cols, rows)
        return

    if state.agent_panel_session != (state.session.session_id if state.session else None):
        state.agent_panel_session = state.session.session_id if state.session else None
        state.agent_panel_offset = 0
        state.agent_panel_live_ids = set()
    live_ids = {row["trace_id"] for row in agent_view["records"] if row["ended_at"] is None} if agent_view else set()
    if live_ids - state.agent_panel_live_ids:
        state.agent_panel_offset = 0
    state.agent_panel_live_ids = live_ids
    todos = list(state.session.task_control.get("todos", [])) if state.session else []
    has_panel_data = bool(agent_view) or bool(todos)
    want_panel = state.sidebar_mode == "open" or (state.sidebar_mode == "auto" and has_panel_data)
    sidebar_width = panel_width(cols, transcript_height) if want_panel else 0
    strip = []
    if state.sidebar_mode != "closed" and has_panel_data and not sidebar_width and transcript_height >= 5:
        strip = render_agent_strip(agent_view, cols, todos=todos)
        transcript_height -= len(strip)
    base_content_cols = cols - sidebar_width - 4 if sidebar_width else cols

    scrollbar_width = (base_content_cols - 1) if sidebar_width else (cols - 2)
    can_scroll = base_content_cols >= 12 and transcript_height >= 2
    with state.stream_lock:
        _flush_stream_fragments(state)
        text_cols = base_content_cols
        rendered = None
        if not can_scroll or not _streaming_fence_overflows(state, transcript_height):
            rendered = _layout_stream_transcript(state, text_cols, row_limit=transcript_height if can_scroll else None)
        if rendered is None:
            text_cols = scrollbar_width
            rendered = _layout_stream_transcript(state, text_cols)
            assert rendered is not None
    header_lines = rendered.headers
    scrollbar_col = scrollbar_width if text_cols == scrollbar_width else None
    total = len(rendered)
    if state.transcript_layout_cols and text_cols != state.transcript_layout_cols:
        if state.transcript_selection is not None:
            state.transcript_selection = None
            state.selection_dragging = False
            state.selection_drag_pos = None
    anchor, state.activity_anchor = state.activity_anchor, None
    anchor_line = next((line for line, group in header_lines.items() if group == anchor[0]), None) if anchor else None
    if anchor and anchor_line is not None:
        # A toggled header stays under the pointer; its details open below it.
        transcript_row = max(0, anchor[1] - header_height)
        state.transcript_scroll_offset = _anchored_scroll_offset(total, transcript_height, anchor_line, transcript_row)
    elif state.transcript_scroll_offset > 0 and text_cols == state.transcript_layout_cols:
        # Offsets count from the bottom, so keep a scrolled-back view on the
        # same text while new output is appended below it.
        state.transcript_scroll_offset += total - state.transcript_total_lines
    state.transcript_scroll_offset = max(0, min(state.transcript_scroll_offset, total - transcript_height))
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    state.transcript_total_lines = total
    state.transcript_view_height = transcript_height
    state.transcript_layout_cols = text_cols
    state.transcript_top_row = header_height
    state.transcript_content_cols = (
        scrollbar_col if scrollbar_col is not None else (base_content_cols if sidebar_width else max(1, cols - 1))
    )
    state.transcript_rendered_lines = rendered
    window_rows = _stream_window_rows(total, state.transcript_scroll_offset, transcript_height)
    state.transcript_window_rows = window_rows
    state.activity_header_rows = {
        row + header_height: header_lines[index] for row, index in enumerate(window_rows) if index in header_lines
    }
    transcript_lines = _window_stream_transcript(rendered, state.transcript_scroll_offset, transcript_height)
    # Anchor the composer while new output streams in.
    transcript_lines += [""] * max(0, transcript_height - len(transcript_lines))

    transcript_lines = _truncate_frame_lines(transcript_lines, text_cols, transcript_height)
    if scrollbar_col is not None and total > transcript_height:
        thumb_top, thumb_height = _compute_scrollbar(total, transcript_height, state.transcript_scroll_offset)
        state.scrollbar_rect = (scrollbar_col, header_height, transcript_height, thumb_top, thumb_height)
        transcript_lines = [
            pad_plain(line, scrollbar_col)
            + (f"{SUBTLE}┃{RESET}" if thumb_top <= row_idx < thumb_top + thumb_height else f"{TEXT_FAINT}│{RESET}")
            for row_idx, line in enumerate(transcript_lines)
        ]
    if sidebar_width:
        if agent_view:
            # Time advances even while the trace revision stays unchanged.
            now = time.time()
            for row in agent_view["records"]:
                if row["ended_at"] is None and row["started_at"]:
                    row["elapsed_seconds"] = max(0.0, now - row["started_at"])
        sidebar, raw_actions = render_agent_panel(
            agent_view,
            sidebar_width,
            transcript_height,
            state.agent_panel_offset,
            todos=todos,
        )
        state.agent_panel_start_col = base_content_cols + 3
        state.agent_panel_actions = {row + header_height: action for row, action in raw_actions.items()}
        transcript_lines = [
            pad_plain(left, base_content_cols) + f" {BORDER}│{RESET} " + right
            for left, right in zip(transcript_lines, sidebar, strict=True)
        ]
    _project_transcript_highlights(state, window_rows, total, header_height)
    chrome = [truncate_plain(line, cols) for line in top_header + strip + input_lines + status_lines]
    frame = chrome[:header_height] + transcript_lines + chrome[header_height:]
    state.frame_renderer.draw(frame, cols, rows)


def _render_screen(args: TtyAppArgs, state: ScreenState) -> None:
    if (
        os.environ.get("pepsicode_LEGACY_TUI") != "1"
        or state.settings_picker
        or state.provider_wizard
        or state.command_picker
    ):
        _render_stream_screen(args, state)
        return

    _flush_stream_fragments(state)
    background_tasks = list_background_tasks()

    # Get contextual help text
    contextual_help = _get_contextual_help(state, args)

    # Build the entire frame into a buffer, then write once
    buf: list[str] = []
    cols, rows = _get_terminal_size()

    # Header
    buf.append(_render_header_panel(args, state))
    buf.append("\n\n")

    has_skills = len(args.tools.get_skills()) > 0

    if state.pending_approval:
        # Permission approval overlay
        buf.append(
            render_permission_prompt(
                state.pending_approval.request,
                expanded=state.pending_approval.details_expanded,
                scroll_offset=state.pending_approval.details_scroll_offset,
                selected_choice_index=state.pending_approval.selected_choice_index,
                feedback_mode=state.pending_approval.feedback_mode,
                feedback_input=state.pending_approval.feedback_input,
            )
        )
        buf.append("\n\n")
        buf.append(
            render_panel(
                "activity",
                render_tool_panel(state.active_tool, state.recent_tools, background_tasks),
            )
        )
        buf.append("\n\n")
        buf.append(
            _render_footer_cached(
                state.status,
                True,
                has_skills,
                background_tasks,
                args.permissions.access_mode.value,
                args.permissions.is_plan_mode,
            )
        )
        state.frame_renderer.draw("".join(buf).splitlines(), cols, rows)
        return

    body_lines = _get_transcript_body_lines(args, state)
    with state.stream_lock:
        transcript_count = len(state.transcript)
        transcript_body = (
            render_transcript(state.transcript, state.transcript_scroll_offset, body_lines)
            if transcript_count
            else f"{render_status_line(None)}\n\nType /help for commands."
        )
    buf.append(
        render_panel(
            "session feed",
            transcript_body,
            right_title=f"{transcript_count} events",
            min_body_lines=body_lines,
        )
    )
    buf.append("\n\n")

    # Prompt
    buf.append(_render_prompt_panel(state, args.cwd))
    buf.append("\n\n")

    # Footer (cached)
    buf.append(
        _render_footer_cached(
            state.status,
            True,
            has_skills,
            background_tasks,
            args.permissions.access_mode.value,
            args.permissions.is_plan_mode,
        )
    )

    # Contextual help line
    if contextual_help:
        buf.append(f"\n{SUBTLE}{contextual_help}{RESET}")

    state.frame_renderer.draw("".join(buf).splitlines(), cols, rows)


# ---------------------------------------------------------------------------
# Cross-platform raw mode stdin
# ---------------------------------------------------------------------------

# Windows msvcrt scan-code -> ANSI escape sequence mapping.
# msvcrt.getwch() returns a two-char sequence for special keys:
#   prefix ('\x00' or '\xe0') + scan-code byte.
# We translate these to the ANSI sequences that input_parser.py already
# understands.
_WIN_SCANCODE_TO_ANSI: dict[int, str] = {
    72: "\x1b[A",  # Up
    80: "\x1b[B",  # Down
    77: "\x1b[C",  # Right
    75: "\x1b[D",  # Left
    71: "\x1b[H",  # Home
    79: "\x1b[F",  # End
    73: "\x1b[5~",  # Page Up
    81: "\x1b[6~",  # Page Down
    83: "\x1b[3~",  # Delete
    82: "\x1b[2~",  # Insert
    # Alt+Arrow (returned with \x00 prefix on some terminals)
    152: "\x1b[1;3A",  # Alt+Up
    160: "\x1b[1;3B",  # Alt+Down
    157: "\x1b[1;3C",  # Alt+Right
    155: "\x1b[1;3D",  # Alt+Left
    # Ctrl+Arrow
    141: "\x1b[1;5A",  # Ctrl+Up
    145: "\x1b[1;5B",  # Ctrl+Down
    116: "\x1b[1;5C",  # Ctrl+Right
    115: "\x1b[1;5D",  # Ctrl+Left
    146: "\x1b[2;5~",  # Ctrl+Insert
}


def _win_read_one_key() -> str:
    """Read one logical key from Windows msvcrt, translating special keys
    into ANSI escape sequences.

    Returns an empty string if no key is available.
    """
    import msvcrt

    if not msvcrt.kbhit():
        return ""

    ch = msvcrt.getwch()

    # Special-key prefix: next char is a scan code
    if ch in ("\x00", "\xe0"):
        if msvcrt.kbhit():
            scan = ord(msvcrt.getwch())
        else:
            # Prefix arrived alone (rare) -- treat as Escape
            return "\x1b"
        return _WIN_SCANCODE_TO_ANSI.get(scan, "")

    # Ctrl+C -> keep as '\x03' so parse_input_chunk handles it
    return ch


def _read_raw_char() -> str:
    """Read a single character from stdin in raw mode, cross-platform."""
    if sys.platform == "win32":
        return _win_read_one_key()
    else:
        import select

        fd = sys.stdin.fileno()
        ready, _, _ = select.select([fd], [], [], 0.05)
        if ready:
            # Use os.read() to bypass Python's TextIOWrapper buffering.
            # In raw/cbreak mode the kernel returns whatever bytes are
            # available, so os.read() won't block.
            data = os.read(fd, 4096)
            return data.decode("utf-8", errors="replace") if data else ""
        return ""


def _read_raw_chunk() -> str:
    """Read all available raw chars as a single chunk."""
    if sys.platform == "win32":
        result = ""
        while True:
            ch = _win_read_one_key()
            if not ch:
                break
            result += ch
        return result
    else:
        import select

        fd = sys.stdin.fileno()
        # First wait with a timeout for initial data
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return ""
        # Read all available bytes in one go.  In raw mode the kernel
        # delivers whatever has arrived so far; os.read() returns
        # immediately with 1..N bytes.
        data = os.read(fd, 4096)
        if not data:
            return ""
        # Drain any remaining bytes without blocking
        while True:
            ready2, _, _ = select.select([fd], [], [], 0)
            if not ready2:
                break
            more = os.read(fd, 4096)
            if not more:
                break
            data += more
        return data.decode("utf-8", errors="replace")


class _RawModeContext:
    """Context manager for raw terminal mode.

    On Unix: switches stdin to raw mode via termios/tty and restores on exit.
    On Windows: msvcrt provides character-at-a-time input natively, but we
    need to ensure the console code page is set for UTF-8 and VT processing
    is enabled.
    """

    def __init__(self) -> None:
        self._old_settings: Any = None
        self._old_cp: int | None = None
        self._old_input_mode: int | None = None
        self._input_handle: Any = None

    def __enter__(self) -> _RawModeContext:
        if sys.platform == "win32":
            # Ensure VT processing is active (idempotent)
            from pepsicode.tui.screen import _enable_windows_vt_processing

            _enable_windows_vt_processing()
            # Switch console to UTF-8 code page for proper Unicode handling
            try:
                import ctypes
                import ctypes.wintypes as wintypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                kernel32.GetStdHandle.restype = wintypes.HANDLE
                kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                self._input_handle = kernel32.GetStdHandle(-10)
                mode = wintypes.DWORD()
                if kernel32.GetConsoleMode(self._input_handle, ctypes.byref(mode)):
                    self._old_input_mode = mode.value
                    # Receive Ctrl+C as input, so selection handling runs before
                    # exit handling. QuickEdit must not intercept mouse drags.
                    # Enable window-size records and virtual terminal input.
                    raw_mode = (mode.value & ~(0x0001 | 0x0002 | 0x0004 | 0x0040)) | 0x0008 | 0x0080
                    kernel32.SetConsoleMode(self._input_handle, raw_mode)
                self._old_cp = kernel32.GetConsoleOutputCP()
                kernel32.SetConsoleOutputCP(65001)  # UTF-8
            except Exception:
                pass
        else:
            import termios

            fd = sys.stdin.fileno()
            self._old_settings = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            # Input flags: disable CR->NL translation and XON/XOFF flow control,
            # strip high bit, and break signal generation.
            new[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON)
            # Output flags: KEEP OPOST so that \n -> \r\n translation still
            # works.  tty.setraw() clears OPOST which causes "staircase"
            # output on Linux/macOS -- every newline only moves down without
            # returning the cursor to column 0.
            # new[1] is intentionally left untouched.
            # Control flags: set 8-bit chars
            new[2] &= ~(termios.CSIZE | termios.PARENB)
            new[2] |= termios.CS8
            # Local flags: disable echo, canonical mode, extended processing,
            # and signal generation from keys (Ctrl-C, Ctrl-Z).
            new[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
            # Special characters: read returns after 1 byte, no timeout.
            new[6][termios.VMIN] = 1
            new[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSAFLUSH, new)
        return self

    def __exit__(self, *_: Any) -> None:
        if sys.platform == "win32":
            if self._old_cp is not None or self._old_input_mode is not None:
                try:
                    import ctypes

                    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                    if self._old_input_mode is not None:
                        kernel32.SetConsoleMode(self._input_handle, self._old_input_mode)
                    if self._old_cp is not None:
                        kernel32.SetConsoleOutputCP(self._old_cp)
                except Exception:
                    pass
        elif self._old_settings is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)


# ---------------------------------------------------------------------------
# Tool shortcut execution
# ---------------------------------------------------------------------------


def _execute_tool_shortcut(
    args: TtyAppArgs,
    state: ScreenState,
    tool_name: str,
    tool_input: Any,
    rerender: Callable[[], None],
    *,
    refresh_skills: bool = False,
) -> None:
    state.is_busy = True
    state._spinner_last_tick_at = 0.0
    state.cancellation_event.clear()
    state.status = f"Running {tool_name}..."
    state.active_tool = tool_name
    state.active_tool_count = 1
    entry_id = _push_transcript_entry(
        state,
        kind="tool",
        toolName=tool_name,
        status="running",
        body=_summarize_tool_input(tool_name, tool_input),
    )
    rerender()

    state.agent_lock = threading.Lock()
    state.agent_result = {"messages": None, "done": False}

    def run_shortcut():
        try:
            result = args.tools.execute(
                tool_name,
                tool_input,
                context=ToolContext(
                    cwd=args.cwd,
                    permissions=args.permissions,
                    hooks=args.hook_engine,
                    memory=args.memory,
                    cancellation_event=state.cancellation_event,
                ),
            )
            state.recent_tools.append({"name": tool_name, "status": "success" if result.ok else "error"})
            output = result.output if result.ok else f"ERROR: {result.output}"
            if result.ok and refresh_skills:
                args.tools.refresh_skills(args.cwd)
                output += "\nSkills refreshed. Use /skills to view them."
            _finish_tool_entry(state, entry_id, "success" if result.ok else "error", output)
            state.transcript_scroll_offset = 0
            state.user_scrolled_away = False
            _drain_tty_hook_notifications(args, state)
        finally:
            state.active_tool = None
            state.active_tool_count = 0
            _finalize_dangling_running_tools(state)
            state.status = None
            with state.agent_lock:
                state.agent_result["done"] = True
            state.is_busy = False
            state._spinner_last_tick_at = 0.0
            rerender()

    state.agent_thread = threading.Thread(target=run_shortcut, daemon=True)
    state.agent_thread.start()


# ---------------------------------------------------------------------------
# Input handling
# ---------------------------------------------------------------------------


def _enqueue_tty_input(args: TtyAppArgs, state: ScreenState, input_text: str, input_mode: InputMode) -> None:
    input_text = input_text.strip()
    if not input_text:
        return
    if input_text.startswith("/queue "):
        input_text, input_mode = input_text[len("/queue ") :].strip(), "follow_up"
    command, _, value = input_text.partition(" ")
    remember = False
    if command == "/agent-stop":
        trace_id = value.strip()
        if not trace_id:
            state.status = "用法：/agent-stop Worker追踪编号"
            return

        def write() -> str:
            stopped = state.input_queue.stop_worker(trace_id)
            return "已取消排队任务" if stopped == "cancelled" else "已请求停止 Worker"

    elif command == "/answer":
        trace_question, _, reply = value.strip().partition(" ")
        if not trace_question or not reply.strip():
            state.status = "用法：/answer 问题编号 回复内容"
            return

        def write() -> str:
            state.input_queue.enqueue(reply, "steer", answer_to=(trace_question,))
            return "已提交 Worker 回复"

    else:
        remember = True

        def write() -> str:
            if state.cancellation_event.is_set():
                raise ValueError("The task is stopping; draft kept for the next task")
            expanded = expand_prompt_command(input_text, args.cwd)
            state.input_queue.enqueue(
                expanded["content"] if expanded else input_text,
                input_mode,
                display_content=input_text if expanded else None,
                command_path=expanded["commandPath"] if expanded else None,
            )
            return "Follow-up queued" if input_mode == "follow_up" else "Instruction queued for the next response"

    draft, cursor = state.input, state.cursor_offset
    state.input, state.cursor_offset = "", 0

    def complete(result: Future) -> None:
        try:
            state.status = result.result()
        except (ValueError, OSError) as error:
            state.status = str(error)
            if not state.input:
                state.input, state.cursor_offset = draft, cursor
            elif draft:
                prefix = draft + "\n\n"
                state.input = prefix + state.input
                state.cursor_offset += len(prefix)
            return
        if remember:
            _remember_history(state, input_text)

    _complete_input_write(state, write, complete)


def _remember_history(state: ScreenState, input_text: str) -> None:
    if not state.history or state.history[-1] != input_text:
        state.history.append(input_text)
        state.session_changed.set()
        _queue_ui_write(state, save_history_entries, list(state.history))
    state.history_index = len(state.history)
    state.history_draft = ""


def _open_command_picker(args: TtyAppArgs, state: ScreenState, command: str) -> bool:
    parts = command.split()
    if parts == ["/permissions", "default"]:
        from pepsicode.workspace_permissions import get_workspace_default

        current = get_workspace_default(args.permissions.workspace_root)
        options = [
            CommandOption(
                f"{label}{' √ 当前默认' if mode == current else ''}", f"/permissions default {mode}", description
            )
            for mode, label, description in PERMISSION_OPTIONS
        ]
        state.command_picker = CommandPicker("工作区新会话默认权限", options, note="不改变当前会话权限。")
        return True
    if parts == ["/hooks"]:
        state.command_picker = CommandPicker(
            "Hooks",
            [
                CommandOption("查看状态", "/hooks list"),
                CommandOption("查看错误", "/hooks errors"),
                CommandOption("重新加载", "/hooks reload"),
                CommandOption("启用 Hook", "/hooks enable"),
                CommandOption("停用 Hook", "/hooks disable"),
                CommandOption("信任项目 Hooks", "/hooks trust", "按现有信任和审批规则执行"),
            ],
        )
        return True
    if len(parts) == 2 and parts[0] == "/hooks" and parts[1] in {"enable", "disable"}:
        hooks = list(args.hook_engine.hooks) if args.hook_engine is not None else []
        options = [
            CommandOption(
                h.id,
                f"/hooks {parts[1]} {h.id}",
                f"{'已启用' if h.enabled else '已停用'} · {'已信任' if h.trusted else '未信任'}",
            )
            for h in hooks
            if h.id and not any(c.isspace() for c in h.id)
        ]
        state.command_picker = CommandPicker(
            "选择要启用的 Hook" if parts[1] == "enable" else "选择要停用的 Hook", options
        )
        return True
    if parts == ["/worktree"]:
        state.command_picker = CommandPicker(
            "Worktree",
            [
                CommandOption("查看工作区列表", "/worktree list"),
                CommandOption("查看状态", "/worktree status"),
                CommandOption("进入工作区", "/worktree enter"),
                CommandOption("退出工作区", "/worktree exit"),
                CommandOption("创建工作区", "/worktree create ", "输入新名称", draft=True),
                CommandOption("清理过期工作区", "/worktree cleanup ", "输入时限后执行", draft=True),
            ],
        )
        return True
    if len(parts) == 2 and parts[0] == "/worktree" and parts[1] in {"enter", "exit"}:
        try:
            from pepsicode.worktree import WorktreeManager

            manager = WorktreeManager(repo_root=args.cwd)
            worktrees = manager.list_worktrees()
            options = [CommandOption(wt.name, f"/worktree {parts[1]} {wt.name}", wt.path) for wt in worktrees]
            state.command_picker = CommandPicker(
                "选择要进入的工作区" if parts[1] == "enter" else "选择要退出的工作区", options
            )
        except Exception as error:  # noqa: BLE001 - show a recoverable picker error
            _push_transcript_entry(state, kind="assistant", body=f"无法读取 worktree：{error}", status="error")
        return True
    if len(parts) == 3 and parts[:2] == ["/worktree", "exit"]:
        name = parts[2]
        state.command_picker = CommandPicker(
            "退出后的处理方式",
            [
                CommandOption("保留工作区", f"/worktree exit {name} keep"),
                CommandOption("删除工作区", f"/worktree exit {name} remove", "删除磁盘上的 worktree"),
            ],
            note=f"工作区：{name}",
        )
        return True
    return False


def _handle_command_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    picker = state.command_picker
    if picker is None:
        return
    if isinstance(event, WheelEvent):
        delta = -1 if event.direction == "up" else 1
    elif isinstance(event, KeyEvent) and event.name in {"up", "down", "pageup", "pagedown"}:
        delta = {"up": -1, "down": 1, "pageup": -8, "pagedown": 8}[event.name]
    elif isinstance(event, KeyEvent) and event.name == "escape":
        state.command_picker = None
        rerender()
        return
    elif isinstance(event, KeyEvent) and event.name == "return" and picker.options:
        option = picker.options[picker.selected]
        state.command_picker = None
        if option.draft:
            state.input, state.cursor_offset = option.value, len(option.value)
        else:
            _handle_input(args, state, rerender, option.value)
        rerender()
        return
    else:
        return
    if picker.options:
        picker.selected = max(0, min(len(picker.options) - 1, picker.selected + delta))
    rerender()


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


def _handle_input(
    args: TtyAppArgs,
    state: ScreenState,
    rerender: Callable[[], None],
    submitted_raw_input: str | None = None,
    input_mode: InputMode = "steer",
) -> bool:
    """Returns True if /exit was typed."""
    _collect_agent_result(args, state)
    input_text = (submitted_raw_input if submitted_raw_input is not None else state.input).strip()
    command, _, command_args = input_text.partition(" ")
    if command == "/panel":
        parts = command_args.split()
        if len(parts) > 1:
            state.status = "Usage: /panel [on|off|auto]"
        else:
            state.status = _toggle_sidebar(state, parts[0] if parts else None)
        state.input, state.cursor_offset, state.composer_scroll_row = "", 0, 0
        rerender()
        return False
    if command == "/agents":
        parts = command_args.split()
        if len(parts) > 1:
            status = "Usage: /agents [trace-id or offset]"
        elif state.session is None:
            status = "No Agent executions recorded."
        else:
            token = parts[0] if parts else ""
            paged = token.isdecimal() and len(token) < 9
            view = session_trace_view(
                state.session,
                trace_id=token if token and not paged else None,
                offset=int(token) if paged else 0,
                limit=5,
            )
            status = format_trace_view(view)
            if view["next_offset"] is not None:
                status += f"\nMore: /agents {view['next_offset']}"
        state.input, state.cursor_offset = "", 0
        _push_transcript_entry(state, kind="assistant", body=status)
        rerender()
        return False
    answer_to, answer_text = None, ""
    if command == "/answer":
        from pepsicode.core.task_control import pending_questions

        answer_to, _, answer_text = command_args.strip().partition(" ")
        if state.is_busy or not state.session or not answer_text.strip():
            state.status = "When the turn ends, use /answer <question-id> <reply>."
            rerender()
            return False
        with recording_session(state.session):
            control = state.session.task_control
            task = control.get("task") or {}
            if answer_to not in {q["id"] for q in pending_questions(control, task.get("id"))}:
                state.status = "Question is no longer pending in the current task."
                rerender()
                return False
    if state.is_busy:
        if input_text == "/paste-image" or input_text == "/image" or input_text.startswith("/image "):
            state.status = "Wait for the current response before sending an image"
            return False
        _enqueue_tty_input(args, state, input_text, input_mode)
        return False

    if not input_text and state.pending_images:
        input_text = "请描述这张图片。"
    if not input_text:
        return False
    if input_text == "/paste-image":
        _paste_clipboard_image(state, rerender)
        return False
    if input_text == "/exit":
        return True

    regenerated_prompt = None
    if input_text.split()[0] in {"/tree", "/fork", "/clone", "/retry"}:
        if state.session is None:
            state.session = create_new_session(args.cwd)
        _snapshot_session(args, state)
        _queue_ui_write(state, save_session, state.session)
        parts = input_text.split()
        try:
            if len(parts) > (1 if parts[0] in {"/clone", "/retry"} else 2):
                raise ValueError("Usage: /tree [entry-id], /fork [user-entry-id], /clone, /retry")
            if parts[0] in {"/tree", "/fork"} and len(parts) == 1:
                view = tree_view(state.session)
                options = []
                for node in view["nodes"]:
                    if parts[0] == "/fork" and node["role"] != "user":
                        continue
                    preview = " ".join("".join(c if c.isprintable() else " " for c in node["preview"]).split())
                    label = f"{'●' if node['active'] else '○'} {'你' if node['role'] == 'user' else '助手'}：{preview or '（空消息）'}"
                    options.append(CommandOption(label, f"{parts[0]} {node['id']}"))
                state.command_picker = CommandPicker(
                    "选择分叉起点" if parts[0] == "/fork" else "选择对话位置",
                    options,
                    note="选择后文件保持现状；选择用户消息会取回草稿。",
                )
                rerender()
                return False
            if parts[0] == "/retry":
                regenerated_prompt = prepare_regeneration(state.session)
                args.messages = list(state.session.messages)
                if args.context_manager:
                    args.context_manager.select_branch(args.messages, args.cwd, args.permissions)
                rebuild_transcript(state.session)
                state.transcript = [_restore_transcript_entry(entry) for entry in state.session.transcript_entries]
                _sync_transcript_index(state)
                state.next_entry_id = max(state.entry_by_id, default=0) + 1
                input_text = regenerated_prompt.get("displayContent", regenerated_prompt["content"])
                if args.runtime is not None:
                    args.runtime.pop("_lastVerification", None)
            else:
                if parts[0] == "/tree":
                    draft = checkout_entry(state.session, parts[1])
                    selected = state.session
                else:
                    selected, draft = copy_session(
                        state.session, entry_id=parts[1] if len(parts) > 1 else None, clone=parts[0] == "/clone"
                    )
                _queue_ui_write(state, save_session, selected)
                _restore_session_into_state(args, state, selected)
                state.input, state.cursor_offset = draft, len(draft)
                state.status = "Conversation branch selected; working-directory files are unchanged."
                rerender()
                return False
        except ValueError as error:
            _push_transcript_entry(state, kind="assistant", body=str(error), status="error")
            return False

    _emit_tty_hook(args, HookEvent.USER_INPUT, data={"user_input": answer_text if answer_to else input_text})
    _drain_tty_hook_notifications(args, state)

    _remember_history(state, input_text)

    # Autosave trigger
    if state.autosave:
        state.autosave.mark_dirty()

    if input_text == "/plan" or input_text.startswith("/plan "):
        plan_path = args.permissions.enter_plan_mode()
        if state.session:
            state.session.access_mode = args.permissions.access_mode.value
            state.session.permission_mode = args.permissions.mode.value
            state.session.plan_file_path = args.permissions.plan_file_path
        task = input_text[len("/plan") :].strip()
        _push_transcript_entry(
            state,
            kind="assistant",
            body=f"Plan mode active — read-only except for:\n{plan_path}",
        )
        if not task:
            state.status = "PLAN mode"
            rerender()
            return False
        input_text = task

    try:
        if answer_to:
            import uuid

            prompt_message = {
                "role": "user",
                "content": answer_text,
                "source": {"kind": "human", "id": uuid.uuid4().hex, "answerTo": [answer_to]},
            }
        elif regenerated_prompt:
            prompt_message = regenerated_prompt
        elif input_text == "/image" or input_text.startswith("/image "):
            prompt_message = image_message(input_text, args.cwd)
        else:
            pasted_image = pasted_image_path(input_text, args.cwd)
            prompt_message = (
                {"role": "user", "content": "请描述这张图片。", "displayContent": input_text, "images": [pasted_image]}
                if pasted_image
                else expand_prompt_command(input_text, args.cwd)
            )
    except ValueError as error:
        _push_transcript_entry(state, kind="assistant", body=str(error), status="error")
        return False

    if state.pending_images and input_text.startswith("/"):
        _push_transcript_entry(
            state, kind="assistant", body="Send the pasted image with a regular message.", status="error"
        )
        return False

    if (state.pending_images or (prompt_message and prompt_message.get("images"))) and args.runtime:
        problem = image_input_error(args.runtime)
        if problem:
            _push_transcript_entry(state, kind="assistant", body=problem, status="error")
            return False

    if input_text.startswith("/"):
        try:
            args.permissions.ensure_local_command_allowed(input_text)
        except RuntimeError as error:
            _push_transcript_entry(state, kind="assistant", body=str(error))
            return False

    if input_text == "/provider add":
        state.settings_picker = None
        state.provider_wizard = create_provider_wizard("custom")
        state.input, state.cursor_offset = "", 0
        rerender()
        return False

    if input_text.startswith("/provider ") and len(input_text.split()) == 2 and input_text.split()[1] != "list":
        identifier = input_text.split()[1]
        try:
            provider_runtime(args.runtime or {"model": "mock"}, identifier)
        except ValueError:
            if identifier in PROVIDERS:
                # A preset without a Key goes straight to its setup instead of an error.
                state.provider_wizard = create_provider_wizard(identifier)
                state.input, state.cursor_offset = "", 0
                rerender()
                return False
        _open_settings_picker(args, state, "model", provider=identifier)
        rerender()
        return False

    if input_text in {"/model", "/effort", "/provider", "/permissions"}:
        _open_settings_picker(args, state, input_text[1:])
        rerender()
        return False

    if _open_command_picker(args, state, input_text):
        rerender()
        return False

    if (
        (not input_text.startswith("/") or prompt_message is not None)
        and args.runtime
        and not isinstance(args.model, MockModelAdapter)
    ):
        problem = model_selection_error(args.runtime)
        if problem:
            _open_settings_picker(args, state, "model", notice=problem, return_input=input_text)
            rerender()
            return False

    # /tools
    if input_text == "/tools":
        _push_transcript_entry(
            state,
            kind="assistant",
            body="\n".join(f"{t.name}: {t.description}" for t in args.tools.list()),
        )
        return False

    if input_text == "/hooks" or input_text.startswith("/hooks "):
        output = (
            args.hook_engine.handle_command(input_text) if args.hook_engine is not None else "Hooks are unavailable."
        )
        _push_transcript_entry(state, kind="assistant", body=output)
        _drain_tty_hook_notifications(args, state)
        return False

    if input_text == "/resume" or input_text.startswith("/resume "):
        session_id = input_text[len("/resume") :].strip()
        if session_id:
            _resume_session_by_id(args, state, session_id)
        else:
            _open_resume_picker(args, state)
        return False

    # Local commands
    local_result = try_handle_local_command(
        input_text,
        tools=args.tools,
        permissions=args.permissions,
        runtime=args.runtime,
        model_adapter=args.model,
        messages=args.messages,
        context_manager=args.context_manager,
        cwd=args.cwd,
    )
    if local_result is not None:
        if input_text.split()[0] in {"/model", "/effort", "/provider"}:
            state.latest_usage = None
        _sync_model_settings_state(args, state)
        _push_transcript_entry(state, kind="assistant", body=local_result)
        return False

    # Tool shortcuts
    shortcut = parse_local_tool_shortcut(input_text)
    if shortcut:
        _execute_tool_shortcut(
            args,
            state,
            shortcut["toolName"],
            shortcut["input"],
            rerender,
            refresh_skills=input_text.split()[:2] == ["/skills", "install"],
        )
        return False

    # Unknown slash commands
    if input_text.startswith("/") and prompt_message is None:
        matches = find_matching_slash_commands(input_text, args.cwd)
        _push_transcript_entry(
            state,
            kind="assistant",
            body=(
                f"Unknown command. Did you mean:\n{chr(10).join(matches)}"
                if matches
                else "Unknown command. Type /help to see available commands."
            ),
        )
        return False

    # Agent turn
    if answer_to:
        input_text = answer_text
    if state.pending_images:
        prompt_message = {
            "role": "user",
            "content": prompt_message["content"] if prompt_message and prompt_message.get("images") else input_text,
            "images": [*(prompt_message.get("images", []) if prompt_message else []), *state.pending_images],
        }
    images = prompt_message.get("images", []) if prompt_message else []
    display_input = f"{input_text} [图片 ×{len(images)}]" if images else input_text
    _push_transcript_entry(state, kind="user", body=display_input)
    state.transcript_scroll_offset = 0
    state.user_scrolled_away = False
    state.status = "Thinking..."
    state.is_busy = True
    state.active_tool_count = 0
    state._spinner_last_tick_at = 0.0
    state.cancellation_event.clear()

    # Update app state
    if state.app_state:
        from pepsicode.core.state import set_busy

        state.app_state.set_state(set_busy())

    rerender()

    pending_tool_entries: dict[str, list[int]] = defaultdict(list)
    aggregated_edit_by_key: dict[str, AggregatedEditProgress] = {}
    aggregated_edit_by_entry_id: dict[int, AggregatedEditProgress] = {}

    # Migrate old sessions once; subsequent turns keep the stable prompt.
    if not args.messages or args.messages[0].get("_prompt_format") != PROMPT_FORMAT_VERSION:
        system = {
            "role": "system",
            "_prompt_format": PROMPT_FORMAT_VERSION,
            "content": build_session_prompt(
                args.cwd,
                governance=bool(args.runtime.get("governance")) if args.runtime else False,
                dynamic_sections=[],
            ),
        }
        if args.messages and args.messages[0].get("role") == "system":
            args.messages[0] = system
        else:
            args.messages.insert(0, system)
    args.messages.append(prompt_message or {"role": "user", "content": input_text})
    state.pending_images.clear()
    if state.session is None:
        state.session = create_new_session(args.cwd)
    state.latest_usage = None

    def finish_thinking() -> None:
        """Mark the reasoning entry being streamed as complete."""
        with state.stream_lock:
            if state.thinking_entry_id is None:
                return
            entry = _merge_stream_fragments(state, state.thinking_entry_id)
            if entry is not None:
                entry.status = None
            state.thinking_entry_id = None
        state.session_changed.set()
        rerender()

    def on_token(token: StreamToken) -> None:
        """Buffer text and reasoning until the UI takes its next snapshot."""
        if token.type == "usage":
            state.latest_usage = token.usage
            rerender()
        elif token.type == "thinking":
            if token.content:
                with state.stream_lock:
                    if state.thinking_entry_id is None:
                        state.thinking_entry_id = _push_transcript_entry(
                            state, kind="thinking", body=token.content, status="running"
                        )
                    else:
                        state.stream_fragments.setdefault(state.thinking_entry_id, []).append(token.content)
                state.session_changed.set()
                _reset_scroll_if_needed(state)
                rerender()
            if token.thinking_block is not None:
                finish_thinking()
        elif token.type == "text":
            finish_thinking()
            with state.stream_lock:
                if state.streaming_entry_id is None:
                    state.streaming_entry_id = _push_transcript_entry(state, kind="assistant", body=token.content)
                elif token.content:
                    state.stream_fragments.setdefault(state.streaming_entry_id, []).append(token.content)
            state.session_changed.set()
            _reset_scroll_if_needed(state)
            rerender()

        elif token.type == "done":
            # Don't clear streaming state here -- let on_assistant_message
            # or on_progress_message finalize it to avoid duplicate entries.
            pass

    def on_assistant_message(content: str) -> None:
        finish_assistant_message(content, is_error=False)

    def on_error_message(content: str) -> None:
        finish_assistant_message(content, is_error=True)

    def finish_assistant_message(content: str, *, is_error: bool) -> None:
        status = "error" if is_error else None
        with state.stream_lock:
            if state.streaming_entry_id is not None:
                # The final response replaces any partially streamed text.
                state.stream_fragments.pop(state.streaming_entry_id, None)
                entry = _stream_entry(state, state.streaming_entry_id)
                if entry is not None:
                    entry.body = content
                    entry.status = status
                state.streaming_entry_id = None
            else:
                _push_transcript_entry(state, kind="assistant", body=content, status=status)
        state.session_changed.set()
        _reset_scroll_if_needed(state)
        rerender()

    def on_progress_message(content: str) -> None:
        with state.stream_lock:
            if state.streaming_entry_id is not None:
                # Text emitted before tool calls becomes a progress entry.
                entry = _merge_stream_fragments(state, state.streaming_entry_id)
                if entry is not None:
                    entry.kind = "progress"
                state.streaming_entry_id = None
            else:
                _push_transcript_entry(state, kind="progress", body=content)
        state.session_changed.set()
        _reset_scroll_if_needed(state)
        rerender()

    def on_tool_start(tool_name: str, tool_input: Any) -> None:
        finish_thinking()
        state.status = f"Running {tool_name}..."
        state.active_tool = tool_name
        state.active_tool_count += 1
        state.tool_start_time = time.monotonic()  # Record tool start time

        target_path = _extract_path_from_tool_input(tool_input)
        can_aggregate = _is_file_edit_tool(tool_name) and target_path is not None

        if can_aggregate:
            key = f"{tool_name}:{target_path}"
            existing = aggregated_edit_by_key.get(key)
            if existing:
                existing.total += 1
                existing.last_output = _summarize_tool_input(tool_name, tool_input)
                entry_id = existing.entry_id
                _update_tool_entry(
                    state,
                    entry_id,
                    "error" if existing.errors > 0 else "running",
                    f"Aggregated {tool_name} for {target_path}\nCompleted: {existing.completed}/{existing.total}",
                )
            else:
                entry_id = _push_transcript_entry(
                    state,
                    kind="tool",
                    toolName=tool_name,
                    status="running",
                    body=_summarize_tool_input(tool_name, tool_input),
                )
                progress = AggregatedEditProgress(
                    entry_id=entry_id,
                    tool_name=tool_name,
                    path=target_path or "",
                    total=1,
                    completed=0,
                    errors=0,
                    last_output=_summarize_tool_input(tool_name, tool_input),
                )
                aggregated_edit_by_key[key] = progress
                aggregated_edit_by_entry_id[entry_id] = progress
        else:
            entry_id = _push_transcript_entry(
                state,
                kind="tool",
                toolName=tool_name,
                status="running",
                body=_summarize_tool_input(tool_name, tool_input),
            )

        pending_tool_entries[tool_name].append(entry_id)
        _reset_scroll_if_needed(state)
        rerender()

    def on_tool_result(tool_name: str, output: str, is_error: bool) -> None:
        pending = pending_tool_entries.get(tool_name, [])
        entry_id = pending.pop(0) if pending else None
        if entry_id is not None:
            aggregated = aggregated_edit_by_entry_id.get(entry_id)
            if aggregated and aggregated.tool_name == tool_name:
                aggregated.completed += 1
                if is_error:
                    aggregated.errors += 1
                aggregated.last_output = output
                done = aggregated.completed >= aggregated.total
                if done:
                    state.recent_tools.append(
                        {
                            "name": f"{tool_name} x{aggregated.total}",
                            "status": "error" if aggregated.errors > 0 else "success",
                        }
                    )
                body = (
                    "\n".join(
                        [
                            f"Aggregated {tool_name} for {aggregated.path}",
                            f"Operations: {aggregated.total}, errors: {aggregated.errors}",
                            f"Last result: {aggregated.last_output}",
                        ]
                    )
                    if done
                    else f"Aggregated {tool_name} for {aggregated.path}\nCompleted: {aggregated.completed}/{aggregated.total}"
                )
                status = "error" if aggregated.errors > 0 else ("success" if done else "running")
                if done:
                    _finish_tool_entry(state, entry_id, status, body)
                    aggregated_edit_by_entry_id.pop(entry_id, None)
                    aggregated_edit_by_key.pop(f"{tool_name}:{aggregated.path}", None)
                else:
                    _update_tool_entry(state, entry_id, status, body)
            else:
                state.recent_tools.append(
                    {
                        "name": tool_name,
                        "status": "error" if is_error else "success",
                    }
                )

                # Error recovery hints
                display_output = output
                if is_error:
                    suggestions = []
                    output_lower = output.lower()
                    if "not found" in output_lower or "no such file" in output_lower:
                        suggestions.append("💡 File not found. Try /ls to see available files")
                    elif "permission" in output_lower or "denied" in output_lower:
                        suggestions.append("💡 Permission denied. Check file access rights")
                    elif "syntax" in output_lower or "error" in output_lower:
                        suggestions.append("💡 Error occurred. Review the output and fix issues")

                    if suggestions:
                        display_output = f"ERROR: {output}\n\n" + "\n".join(suggestions)
                    else:
                        display_output = f"ERROR: {output}"

                _finish_tool_entry(state, entry_id, "error" if is_error else "success", display_output)

        state.active_tool = None
        remaining = sum(len(v) for v in pending_tool_entries.values())
        state.active_tool_count = remaining
        if remaining > 0:
            state.status = f"{remaining} tool(s) still running..."
        else:
            state.status = None
        _reset_scroll_if_needed(state)
        rerender()

    args.permissions.begin_turn()

    def on_input_queue(update: dict) -> None:
        state.session_changed.set()
        state.pending_inputs = update["pending"]
        for item in update["delivered"]:
            _push_transcript_entry(state, kind="user", body=item.get("display_content") or item["content"])
        with state.stream_lock:
            state.returned_inputs.extend(item.get("display_content") or item["content"] for item in update["returned"])
        rerender()

    session = state.session

    def start_input_queue() -> None:
        record_messages(session, args.messages)
        state.input_queue.bind_session(session)
        state.input_queue.start(on_input_queue)

    input_queue_started = _queue_ui_write(state, start_input_queue)

    def on_usage(usage: dict) -> None:
        state.latest_usage = usage
        rerender()

    def on_tool_event(event: str, data: dict) -> None:
        if data.get("trace_id") and event in {"tool/call", "tool/result"}:
            rerender()

    # Run agent turn in background thread to keep UI responsive
    agent_result: dict = {"messages": None}
    agent_thread_lock = threading.Lock()

    def _run_agent_background():
        nonlocal agent_result
        try:
            if input_queue_started is not None:
                input_queue_started.result()
            # Use streaming agent turn for real-time token output
            with recording_session(state.session):
                next_messages = run_verified_turn(
                    runtime=args.runtime,
                    runner=run_agent_turn_stream,
                    input_queue=state.input_queue,
                    model=args.model,
                    tools=args.tools,
                    messages=list(args.messages),  # Copy to avoid race condition
                    cwd=args.cwd,
                    permissions=args.permissions,
                    on_token=on_token,
                    on_tool_start=on_tool_start,
                    on_tool_result=on_tool_result,
                    on_tool_event=on_tool_event,
                    on_assistant_message=on_assistant_message,
                    on_error_message=on_error_message,
                    on_progress_message=on_progress_message,
                    context_manager=args.context_manager,
                    cost_tracker=state.cost_tracker,
                    on_usage=on_usage,
                    hook_engine=args.hook_engine,
                    memory=args.memory,
                    cancellation_event=state.cancellation_event,
                )
            if args.context_manager:
                args.context_manager.messages = [dict(message) for message in next_messages]
            with agent_thread_lock:
                agent_result["messages"] = next_messages
        except Exception as e:
            message = f"Task failed: {e}"
            _push_transcript_entry(state, kind="assistant", body=message, status="error")
            agent_result["messages"] = [*args.messages, {"role": "assistant", "content": message, "isError": True}]
        finally:
            state.input_queue.close()
            args.permissions.end_turn()
            # Persist context state to disk so /context can read it
            if args.context_manager:
                try:
                    from pepsicode.context.context_manager import save_context_state

                    save_context_state(args.context_manager)
                except Exception:
                    pass
            _flush_stream_fragments(state)
            state.active_tool = None
            state.active_tool_count = 0
            state._spinner_last_tick_at = 0.0
            state.status = None
            with state.stream_lock:
                state.streaming_entry_id = None
            finish_thinking()
            _drain_tty_hook_notifications(args, state)
            with agent_thread_lock:
                state.is_busy = False
                agent_result["done"] = True
            rerender()

    agent_thread = threading.Thread(target=_run_agent_background, daemon=True)
    agent_thread.start()
    state.agent_thread = agent_thread
    # Assign lock BEFORE result -- the main loop checks agent_result first,
    # so the lock must already be available to avoid AttributeError.
    state.agent_lock = agent_thread_lock
    state.agent_result = agent_result

    # Return immediately - agent runs in background
    return False


# ---------------------------------------------------------------------------
# Main event-driven TTY app
# ---------------------------------------------------------------------------


def _session_memory(cwd: str) -> Any:
    """Return the process memory manager, creating the file-backed default."""
    from pepsicode.context.memory import create_memory_manager

    return create_memory_manager(cwd)


def run_tty_app(
    *,
    runtime: dict | None,
    tools: ToolRegistry,
    model: ModelAdapter,
    messages: list[ChatMessage],
    cwd: str,
    permissions: PermissionManager,
    resume_session: str | None = None,
    list_sessions_only: bool = False,
    cost_tracker: CostTracker | None = None,
    trace_manager: Any | None = None,
    hook_engine: HookEngine | None = None,
    memory: Any | None = None,
) -> list[ChatMessage]:
    """Event-driven full-screen TTY application, ported from the TypeScript version.

    Args:
        resume_session: Session ID to resume, or "latest" for most recent
        list_sessions_only: If True, print session list and exit
        cost_tracker: Shared cost tracker (reused for sub-agent token tracking)
        trace_manager: Shared trace manager for sub-agent observability
    """

    context_manager = None
    if runtime:
        from pepsicode.context.context_manager import ContextManager

        context_manager = ContextManager(model=runtime.get("model", "default"))
        update_context_window(runtime, context_manager)
        if hasattr(model, "summarize"):
            context_manager.summarizer = model.summarize

    args = TtyAppArgs(
        runtime=runtime,
        tools=tools,
        model=model,
        messages=messages,
        cwd=cwd,
        permissions=permissions,
        context_manager=context_manager,
        cost_tracker=cost_tracker,
        trace_manager=trace_manager,
        hook_engine=hook_engine,
        memory=memory if memory is not None else _session_memory(cwd),
    )

    # Session initialization
    session: SessionData | None = None

    if list_sessions_only:
        sessions = list_sessions()
        print(format_session_list(sessions))
        return messages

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
                return messages
            if not same_workspace(cwd, session.workspace):
                print(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
                return messages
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

    state = ScreenState(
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
            _open_settings_picker(args, state, "model", notice=problem)

    # Restore session state if resuming
    if session.messages:
        if not session.transcript_entries:
            rebuild_transcript(session)
        # Restore messages
        args.messages.clear()
        args.messages.extend(session.messages)

        # Restore transcript entries
        for entry_data in session.transcript_entries:
            entry = _restore_transcript_entry(entry_data)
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

    # Wire up permission prompt handler
    approval_event = threading.Event()
    approval_result: dict[str, Any] = {}

    def _permission_prompt_handler(request: dict[str, Any]) -> dict[str, Any]:
        from pepsicode.execution.runtime import current_scope

        nonlocal approval_result
        scope = current_scope()
        approval_event.clear()
        state.pending_approval = PendingApproval(
            request=request,
            resolve=lambda r: None,
        )
        # Signal the main thread's throttled renderer to show the approval UI.
        # Do NOT call _render_screen() here -- we're on the agent thread and
        # writing to stdout concurrently with the main thread would corrupt
        # the terminal display.  request() only sets a pending flag; the main
        # event loop's next flush() will do the actual render safely.
        rerender()
        try:
            while not approval_event.wait(0.05):
                if scope:
                    scope.check_cancelled()
                if state.cancellation_event.is_set():
                    return {"decision": "deny_once"}
            if scope:
                scope.check_cancelled()
            if state.cancellation_event.is_set():
                return {"decision": "deny_once"}
            return approval_result.copy()
        finally:
            state.pending_approval = None
            rerender()

    original_permission_prompt = permissions.prompt
    permissions.prompt = _permission_prompt_handler

    wakeup = _TerminalWakeup()
    throttled = _ThrottledRenderer(lambda: _render_screen(args, state), wake=wakeup.notify)

    def rerender() -> None:
        throttled.request()

    input_decoder = TerminalInputDecoder()
    should_exit = False
    last_session_revision = None

    # Set console to UTF-8 on Windows before any render -- avoids garbled
    # CJK on Chinese/Japanese systems where the default code page may be
    # 936/932 (the _RawModeContext also sets this, but enters AFTER the
    # first _render_screen call).
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except Exception:
            pass

    enter_alternate_screen()
    hide_cursor()

    # On Unix, listen for SIGWINCH so terminal resizes are picked up
    # immediately.
    # signal.signal() can only be called from the main thread.
    resized = False
    _prev_sigwinch = None
    if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
        import signal as _signal

        def _on_sigwinch(_signum: int, _frame: Any) -> None:
            nonlocal resized
            resized = True
            wakeup.notify()

        try:
            _prev_sigwinch = _signal.signal(_signal.SIGWINCH, _on_sigwinch)
        except (OSError, ValueError):
            # Couldn't set signal handler (e.g. not main thread despite check)
            _prev_sigwinch = None

    state.io_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tui-io")
    state.io_wake = wakeup.notify
    try:
        throttled.force()
        last_terminal_size = _get_terminal_size()
        resize_poll = sys.platform == "win32" or _prev_sigwinch is None
        next_size_check = _ui_clock() + 0.1
        last_agent_state = None

        with _RawModeContext():
            while not should_exit:
                now = _ui_clock()
                if state.session:
                    todos = state.session.task_control.get("todos", [])
                    todo_sig = tuple((item.get("id"), item.get("status"), item.get("content")) for item in todos)
                    revision = (state.session.session_id, state.session.agent_traces.sequence, todo_sig)
                    if revision != last_session_revision:
                        if last_session_revision is not None and revision[0] == last_session_revision[0]:
                            state.session_changed.set()
                        last_session_revision = revision
                    agent_state = (
                        revision,
                        int(now) if state.is_busy and state.session.agent_traces.has_records() else 0,
                    )
                    if agent_state != last_agent_state:
                        last_agent_state = agent_state
                        rerender()
                if resized or wakeup.resized or (resize_poll and now >= next_size_check):
                    resized = False
                    wakeup.resized = False
                    invalidate_terminal_size_cache()
                    terminal_size = _get_terminal_size()
                    next_size_check = now + 0.1
                    if terminal_size != last_terminal_size:
                        last_terminal_size = terminal_size
                        throttled.force()
                if _drain_input_writes(state):
                    rerender()
                # Check if background agent thread completed
                if _collect_agent_result(args, state):
                    plan_followup = args.permissions.consume_plan_followup()
                    if state.session:
                        state.session.access_mode = args.permissions.access_mode.value
                        state.session.permission_mode = args.permissions.mode.value
                        state.session.plan_file_path = args.permissions.plan_file_path
                        if state.autosave:
                            state.autosave.mark_dirty()
                    if plan_followup and not state.is_busy:
                        _handle_input(args, state, rerender, submitted_raw_input=plan_followup)

                previous_save = state.autosave_pending
                autosave_wait = _autosave_if_due(args, state)
                if state.autosave_pending is not None and state.autosave_pending is not previous_save:
                    state.autosave_pending.add_done_callback(lambda _: wakeup.notify())

                busy_tick = _tick_busy_spinner(state, now)
                selection_tick = _tick_selection_autoscroll(args, state, now)
                if busy_tick or selection_tick or state.trace_refresh_deferred:
                    throttled.request()
                sharks_due = _home_sharks_tick_due(args, state, now)
                throttled.flush((lambda: _draw_home_foreground(state)) if sharks_due else None)

                render_deadline = throttled.deadline()
                selection_deadline = _selection_scroll_deadline(state)
                deadlines = [
                    value
                    for value in (
                        render_deadline,
                        next_size_check if resize_poll else None,
                        now + autosave_wait if autosave_wait is not None else None,
                        selection_deadline,
                    )
                    if value is not None
                ]
                if state.is_busy and state.pending_approval is None:
                    deadlines.append(state._spinner_last_tick_at + _BUSY_SPINNER_INTERVAL)
                if state.is_busy and state.session and state.session.agent_traces.has_records():
                    deadlines.append(math.floor(now) + 1)
                sharks_animating = _home_sharks_animating(args, state)
                if sharks_animating:
                    last = state.home_sharks.last_frame_at
                    shark_deadline = now if last is None else last + FRAME_INTERVAL
                    render_slot = throttled.deadline(include_idle=True)
                    if render_slot is not None:
                        deadlines.append(max(shark_deadline, render_slot))
                timeout = max(0.0, min(deadlines) - _ui_clock()) if deadlines else None
                active = (
                    state.is_busy or sharks_animating or render_deadline is not None or selection_deadline is not None
                )
                if not wakeup.wait(timeout, active=active):
                    continue

                if sys.platform == "win32":
                    keys = []
                    while ch := _win_read_one_key():
                        keys.append(ch)
                    chunk = "".join(keys)
                else:
                    import select

                    fd = sys.stdin.fileno()
                    raw = os.read(fd, 4096)
                    if not raw:
                        should_exit = True
                        continue
                    chunks = [raw]
                    while select.select([fd], [], [], 0)[0]:
                        more = os.read(fd, 4096)
                        if not more:
                            break
                        chunks.append(more)
                    chunk = b"".join(chunks)

                if not chunk:
                    continue

                for event in input_decoder.feed(chunk):
                    try:
                        _handle_event(args, state, event, rerender, approval_event, approval_result)
                    except SystemExit:
                        should_exit = True
                        break
                    except Exception as e:
                        # Log the event-handling error but keep the main loop running
                        logging.debug("Event handling error: %s", e, exc_info=True)

                # Keep input feedback independent of the streaming throttle.
                if not should_exit and throttled.deadline() is not None:
                    throttled.force()

    finally:
        if state.is_busy:
            state.cancellation_event.set()
            approval_event.set()
            if state.agent_thread is not None:
                state.agent_thread.join(timeout=2)
        _collect_agent_result(args, state)
        # Restore previous SIGWINCH handler on Unix
        if _prev_sigwinch is not None and sys.platform != "win32":
            import signal as _signal

            _signal.signal(_signal.SIGWINCH, _prev_sigwinch)

        show_cursor()
        exit_alternate_screen()
        permissions.prompt = original_permission_prompt

        wakeup.close()
        try:
            # Settle any admission/removal and its history update before saving the final session.
            state.io_worker.submit(lambda: None).result()
            _drain_input_writes(state)
            if state.session:

                def save_final_session() -> None:
                    _snapshot_session(args, state)
                    if state.autosave:
                        state.autosave.force_save()
                    else:
                        save_session(state.session)

                state.io_worker.submit(save_final_session).result()
        finally:
            state.io_worker.shutdown()
            state.io_worker = None
            state.io_wake = None

        if state.session:
            _emit_tty_hook(
                args,
                HookEvent.SESSION_SAVE,
                data={"session_id": state.session.session_id, "message_count": len(args.messages)},
            )

            if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
                print(
                    f"\nSession saved: {state.session.session_id[:8]} "
                    f"(resume with: python -m pepsicode.main --resume {state.session.session_id})"
                )

    return args.messages


def _handle_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Process a single parsed input event.

    Routes the event to the appropriate handler based on current state:
    - Ctrl+C: Copy a selection, stop the current task, or confirm idle exit
    - Pending approval: Handle permission dialog input
    - Normal mode: Handle input, navigation, and commands

    Args:
        args: Application arguments (tools, model, permissions)
        state: Current screen state
        event: Parsed input event from terminal
        rerender: Function to trigger screen redraw
        approval_event: Threading event for approval synchronization
        approval_result: Dict to store approval decision
    """
    is_interrupt = _is_ctrl_c(event)
    if not is_interrupt:
        state.exit_requested_at = None
    if _handle_selection_event(state, event, rerender, args=args):
        state.exit_requested_at = None
        return
    if is_interrupt:
        if state.is_busy:
            state.cancellation_event.set()
            state.exit_requested_at = None
            state.status = "Stopping current task..."
            rerender()
            return
        now = time.monotonic()
        if state.exit_requested_at is not None and now - state.exit_requested_at <= 2:
            raise SystemExit(0)
        state.exit_requested_at = now
        rerender()
        return

    if isinstance(event, PasteEvent):
        # Pasted controls must never submit a message, approve a tool, or select
        # a slash command. Keep newlines and tabs as part of the draft.
        text = "".join(char for char in event.text if char >= " " or char in "\n\t")
        if state.pending_approval is not None:
            if state.pending_approval.feedback_mode:
                state.pending_approval.feedback_input += text.replace("\n", " ")
        elif state.provider_wizard is not None:
            _handle_provider_wizard_event(args, state, TextEvent(text.strip(), False, False), rerender)
        elif state.settings_picker is None and state.command_picker is None and state.resume_picker_sessions is None:
            try:
                image = pasted_image_path(text, args.cwd)
            except ValueError as error:
                state.status = str(error)
                rerender()
                return
            if image is not None:
                state.pending_images.append(image)
                state.status = f"Image attached ({len(state.pending_images)}); type a message and press Enter"
            else:
                state.input = state.input[: state.cursor_offset] + text + state.input[state.cursor_offset :]
                state.cursor_offset += len(text)
        rerender()
        return

    # ---------- Pending approval mode ----------
    # Capture locally to avoid TOCTOU -- the agent thread may clear
    # state.pending_approval between our check and the handler's use.
    pending = state.pending_approval
    if pending is not None:
        _handle_pending_approval_event(state, pending, event, rerender, approval_event, approval_result)
        return

    if state.resume_picker_sessions is not None:
        _handle_resume_picker_event(args, state, event, rerender)
        return

    # ---------- Normal mode ----------
    _handle_normal_mode_event(args, state, event, rerender)


# ---------------------------------------------------------------------------
# Pending approval event handlers
# ---------------------------------------------------------------------------


def _handle_resume_picker_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
) -> None:
    sessions = state.resume_picker_sessions or []
    if not sessions:
        state.resume_picker_sessions = None
        state.resume_picker_index = 0
        state.status = None
        rerender()
        return

    if isinstance(event, KeyEvent):
        if event.name == "escape":
            state.resume_picker_sessions = None
            state.resume_picker_index = 0
            state.status = "Resume cancelled"
            rerender()
            return
        if event.name == "up":
            state.resume_picker_index = max(0, state.resume_picker_index - 1)
            rerender()
            return
        if event.name == "down":
            state.resume_picker_index = min(len(sessions) - 1, state.resume_picker_index + 1)
            rerender()
            return
        if event.name == "pageup":
            state.resume_picker_index = max(0, state.resume_picker_index - 8)
            rerender()
            return
        if event.name == "pagedown":
            state.resume_picker_index = min(len(sessions) - 1, state.resume_picker_index + 8)
            rerender()
            return
        if event.name == "return":
            selected = sessions[state.resume_picker_index]
            _resume_session_by_id(args, state, selected.session_id)
            rerender()
            return

    if isinstance(event, WheelEvent):
        delta = -1 if event.direction == "up" else 1
        state.resume_picker_index = max(0, min(len(sessions) - 1, state.resume_picker_index + delta))
        rerender()
        return

    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "d":
        selected = sessions[state.resume_picker_index]
        if delete_session(selected.session_id):
            sessions = _session_rows_for_picker(args.cwd)
            if not sessions:
                state.resume_picker_sessions = None
                state.resume_picker_index = 0
                state.status = "Deleted session; no saved sessions remain."
            else:
                state.resume_picker_sessions = sessions
                state.resume_picker_index = min(state.resume_picker_index, len(sessions) - 1)
                state.status = f"Deleted session {selected.session_id[:8]}"
        else:
            state.status = f"Could not delete session {selected.session_id[:8]}"
        rerender()


def _handle_pending_approval_event(
    state: ScreenState,
    pending: Any,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Handle input events while a permission approval is pending.

    ``pending`` is captured by the caller to avoid TOCTOU races with the
    agent thread (which may set ``state.pending_approval = None`` after an
    approval event is signalled).
    """
    if pending.feedback_mode:
        _handle_feedback_mode_event(state, event, rerender, approval_event, approval_result)
        return

    if isinstance(event, KeyEvent):
        if _handle_pending_approval_key(state, event, rerender, approval_event, approval_result):
            return

    if isinstance(event, TextEvent) and not event.ctrl:
        if _handle_pending_approval_text(state, event, rerender, approval_event, approval_result):
            return

    if isinstance(event, WheelEvent):
        if _handle_pending_approval_wheel(state, event, rerender):
            return


def _handle_pending_approval_key(
    state: ScreenState,
    event: KeyEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> bool:
    """Handle key events during pending approval. Returns True if handled."""
    if event.name == "escape":
        approval_result.clear()
        approval_result["decision"] = "deny_once"
        approval_event.set()
        rerender()
        return True

    if event.name == "return":
        _confirm_pending_choice(state, rerender, approval_event, approval_result)
        return True

    if event.name == "up" and _move_pending_approval_selection(state, -1):
        rerender()
        return True

    if event.name == "down" and _move_pending_approval_selection(state, 1):
        rerender()
        return True

    if event.name == "pageup" and _scroll_pending_approval_by(state, -5):
        rerender()
        return True

    if event.name == "pagedown" and _scroll_pending_approval_by(state, 5):
        rerender()
        return True

    if event.ctrl and event.name == "o" and _toggle_pending_approval_expand(state):
        rerender()
        return True

    # Printable choice keys are handled by the TextEvent handler.
    return False


def _handle_pending_approval_text(
    state: ScreenState,
    event: TextEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> bool:
    """Handle text events during pending approval. Returns True if handled."""
    pending = state.pending_approval

    if event.text == "v" and _toggle_pending_approval_expand(state):
        rerender()
        return True

    # Check digit keys for choices
    choices = pending.request.get("choices", [])
    for choice in choices:
        if event.text == choice.get("key"):
            _select_pending_choice(state, choice, rerender, approval_event, approval_result)
            return True

    return False


def _handle_pending_approval_wheel(
    state: ScreenState,
    event: WheelEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle wheel events during pending approval for scrolling. Returns True if handled."""
    delta = -3 if event.direction == "up" else 3
    if _scroll_pending_approval_by(state, delta):
        rerender()
        return True
    return False


def _confirm_pending_choice(
    state: ScreenState,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Confirm the selected permission choice."""
    pending = state.pending_approval
    choices = pending.request.get("choices", [])

    if choices and 0 <= pending.selected_choice_index < len(choices):
        choice = choices[pending.selected_choice_index]
        _select_pending_choice(state, choice, rerender, approval_event, approval_result)
    else:
        approval_result.clear()
        approval_result["decision"] = "allow_once"
        approval_event.set()
        rerender()


def _select_pending_choice(
    state: ScreenState,
    choice: dict,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Select a permission choice and resolve."""
    pending = state.pending_approval
    decision = choice.get("decision", "allow_once")

    if pending is None:
        return

    if decision == "deny_with_feedback":
        pending.feedback_mode = True
        pending.feedback_input = ""
        rerender()
        return

    approval_result.clear()
    approval_result["decision"] = decision
    approval_event.set()
    rerender()


# ---------------------------------------------------------------------------
# Normal mode event handlers
# ---------------------------------------------------------------------------


def _handle_normal_mode_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
) -> None:
    """Handle input events in normal mode (no pending approval)."""
    if state.provider_wizard is not None:
        _handle_provider_wizard_event(args, state, event, rerender)
        return
    if state.command_picker is not None:
        _handle_command_picker_event(args, state, event, rerender)
        return
    if state.settings_picker is not None:
        _handle_settings_picker_event(args, state, event, rerender)
        return
    visible_commands = _get_visible_commands(state.input, getattr(args, "cwd", None))

    if isinstance(event, KeyEvent):
        if _handle_normal_mode_key(args, state, event, visible_commands, rerender):
            return
    elif isinstance(event, TextEvent):
        if _handle_normal_mode_text(args, state, event, visible_commands, rerender):
            return
    elif isinstance(event, WheelEvent):
        if _handle_normal_mode_wheel(args, state, event, rerender):
            return


def _handle_normal_mode_key(
    args: TtyAppArgs,
    state: ScreenState,
    event: KeyEvent,
    visible_commands: list,
    rerender: Callable[[], None],
) -> bool:
    """Handle key events in normal mode. Returns True if handled."""
    if event.ctrl and event.name == "b":
        state.status = _toggle_sidebar(state)
        rerender()
        return True
    if event.ctrl and event.name == "g":
        _remove_pending_image(state, rerender)
        return True
    if event.ctrl and event.name == "v":
        _paste_clipboard_image(state, rerender)
        return True
    if event.ctrl and event.name in {"a", "e", "u", "p", "n"}:
        return _handle_normal_mode_text(
            args, state, TextEvent(text=event.name, ctrl=True, meta=event.meta), visible_commands, rerender
        )
    # Shift+Enter / Ctrl+Enter / Ctrl+J / idle Alt+Enter -> insert newline
    if (event.name == "return" and (event.shift or event.ctrl or (event.meta and not state.is_busy))) or (
        event.ctrl and event.name == "j"
    ):
        state.input = state.input[: state.cursor_offset] + "\n" + state.input[state.cursor_offset :]
        state.cursor_offset += 1
        state.selected_slash_index = 0
        state.history_index = len(state.history)
        rerender()
        return True
    # Return -> submit input or select slash command
    if event.name == "return":
        _handle_normal_mode_return(
            args, state, visible_commands, rerender, input_mode="follow_up" if event.meta else "steer"
        )
        return True

    if event.name == "up" and event.meta and state.pending_inputs:
        item_id = state.pending_inputs[-1]["id"]

        def complete(result: Future) -> None:
            try:
                result.result()
            except (ValueError, OSError) as error:
                state.status = str(error)
            _restore_returned_inputs(state)

        _complete_input_write(state, partial(state.input_queue.remove, item_id), complete)
        rerender()
        return True

    # Tab -> autocomplete slash command
    if event.name == "tab" and visible_commands:
        _handle_normal_mode_tab(state, visible_commands, rerender)
        return True

    # Plain Tab switches between planning and normal work without submitting
    # the draft or approving a plan. Slash commands retain their completion.
    if event.name == "tab" and not event.ctrl and not event.meta:
        if state.is_busy or state.input.lstrip().startswith("/"):
            return True
        try:
            if args.permissions.is_plan_mode:
                args.permissions.leave_plan_mode()
                state.status = "Build mode · plan not approved"
            else:
                args.permissions.enter_plan_mode()
                state.status = "Plan mode"
            if state.session:
                state.session.access_mode = args.permissions.access_mode.value
                state.session.permission_mode = args.permissions.mode.value
                state.session.plan_file_path = args.permissions.plan_file_path
                if state.autosave:
                    state.autosave.mark_dirty()
        except (OSError, RuntimeError) as error:
            state.status = f"Unable to switch mode: {error}"
        rerender()
        return True

    # Navigation and editing keys
    if _handle_normal_mode_navigation(state, event, rerender):
        return True

    # Ctrl-O -> fold/unfold the latest finished turn's activity
    if event.ctrl and event.name == "o":
        if _toggle_latest_activity_group(state):
            rerender()
        return True

    # Ctrl shortcuts (P, N handled in text handler)
    # PageUp/PageDown -> scroll transcript by most of a screen
    page = max(1, state.transcript_view_height - 2) if state.transcript_view_height else 8
    if event.name == "pageup" and _scroll_transcript_by(args, state, page):
        rerender()
        return True

    if event.name == "pagedown" and _scroll_transcript_by(args, state, -page):
        rerender()
        return True

    # Up/Down arrows (history or command selection)
    if event.name == "up":
        _handle_up_arrow(args, state, visible_commands, rerender)
        return True

    if event.name == "down":
        _handle_down_arrow(args, state, visible_commands, rerender)
        return True

    return False


def _paste_clipboard_image(state: ScreenState, rerender: Callable[[], None]) -> None:
    if state.is_busy:
        state.status = "Wait for the current response before pasting an image"
    else:
        try:
            image = read_clipboard_image()
            if image is None:
                state.status = "No image in the clipboard"
            else:
                state.pending_images.append(image)
                state.status = f"Image attached ({len(state.pending_images)}); type a message and press Enter"
        except ValueError as error:
            state.status = str(error)
    rerender()


def _remove_pending_image(state: ScreenState, rerender: Callable[[], None]) -> None:
    if state.pending_images:
        state.pending_images.pop()
        state.status = f"Image removed ({len(state.pending_images)} remaining)"
    rerender()


def _handle_normal_mode_return(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
    input_mode: InputMode = "steer",
) -> None:
    """Handle Return key in normal mode."""
    if state.is_busy and state.input.strip().partition(" ")[0] not in {"/agents", "/answer", "/panel"}:
        # Admission can race with worker settlement. A closed queue keeps the
        # draft; it must never accidentally start a second run here.
        _enqueue_tty_input(args, state, state.input, input_mode)
        rerender()
        return
    if visible_commands and 0 <= state.selected_slash_index < len(visible_commands):
        selected = visible_commands[state.selected_slash_index]
        usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
        # If input already matches the command exactly, submit instead of completing
        picker_commands = {
            "/model",
            "/effort",
            "/provider",
            "/permissions",
            "/permissions default",
            "/tree",
            "/fork",
            "/resume",
            "/hooks",
            "/worktree",
            "/worktree enter",
            "/worktree exit",
        }
        if state.input.strip() == usage or usage in picker_commands:
            state.selected_slash_index = 0
            submitted = usage if usage in picker_commands else state.input
            state.input = ""
            state.cursor_offset = 0
            state.composer_scroll_row = 0
            rerender()
            if _handle_input(args, state, rerender, submitted):
                raise SystemExit(0)
            rerender()
            return
        # Otherwise, complete the command in the input field
        state.input = usage
        state.cursor_offset = len(state.input)
        state.composer_scroll_row = 0
        state.selected_slash_index = 0
        rerender()
        return

    submitted = state.input
    state.input = ""
    state.cursor_offset = 0
    state.composer_scroll_row = 0
    state.selected_slash_index = 0
    rerender()
    if _handle_input(args, state, rerender, submitted):
        raise SystemExit(0)
    rerender()


def _handle_normal_mode_tab(
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Tab key for slash command autocompletion."""
    selected = visible_commands[min(state.selected_slash_index, len(visible_commands) - 1)]
    usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
    state.input = usage + " "
    state.cursor_offset = len(state.input)
    state.selected_slash_index = 0
    rerender()


def _handle_normal_mode_navigation(
    state: ScreenState,
    event: KeyEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle navigation and editing keys. Returns True if handled."""
    if event.name == "backspace" and state.cursor_offset == 0 and state.pending_images:
        _remove_pending_image(state, rerender)
        return True
    if event.name == "backspace" and state.cursor_offset > 0:
        state.input = state.input[: state.cursor_offset - 1] + state.input[state.cursor_offset :]
        state.cursor_offset -= 1
        state.selected_slash_index = 0
        rerender()
        return True

    if event.name == "delete" and state.cursor_offset < len(state.input):
        state.input = state.input[: state.cursor_offset] + state.input[state.cursor_offset + 1 :]
        state.selected_slash_index = 0
        rerender()
        return True

    if event.name == "home":
        state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "home")
        rerender()
        return True

    if event.name == "end":
        state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "end")
        rerender()
        return True

    if event.name == "left":
        state.cursor_offset = max(0, state.cursor_offset - 1)
        rerender()
        return True

    if event.name == "right":
        state.cursor_offset = min(len(state.input), state.cursor_offset + 1)
        rerender()
        return True

    if event.name == "escape":
        state.input = ""
        state.pending_images.clear()
        state.cursor_offset = 0
        state.composer_scroll_row = 0
        state.selected_slash_index = 0
        rerender()
        return True

    return False


def _handle_up_arrow(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Up arrow key."""
    if visible_commands:
        state.selected_slash_index = (state.selected_slash_index - 1 + len(visible_commands)) % len(visible_commands)
        rerender()
        return
    if state.input:
        prompt_width = state.composer_prompt_width or max(4, _get_terminal_size()[0] - 8)
        moved = move_cursor_vertical(state.input, state.cursor_offset, prompt_width, -1)
        if moved is not None:
            state.cursor_offset = moved
            rerender()
            return
    if _history_up(state):
        rerender()


def _handle_down_arrow(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Down arrow key."""
    if visible_commands:
        state.selected_slash_index = (state.selected_slash_index + 1) % len(visible_commands)
        rerender()
        return
    if state.input:
        prompt_width = state.composer_prompt_width or max(4, _get_terminal_size()[0] - 8)
        moved = move_cursor_vertical(state.input, state.cursor_offset, prompt_width, 1)
        if moved is not None:
            state.cursor_offset = moved
            rerender()
            return
    if _history_down(state):
        rerender()


def _handle_normal_mode_text(
    args: TtyAppArgs,
    state: ScreenState,
    event: TextEvent,
    visible_commands: list,
    rerender: Callable[[], None],
) -> bool:
    """Handle text events in normal mode. Returns True if handled."""
    if event.meta and event.text.lower() == "v":
        _paste_clipboard_image(state, rerender)
        return True
    # Digit quick-select for slash commands (1-9)
    if visible_commands and event.text.isdigit() and not event.ctrl:
        idx = int(event.text) - 1
        if 0 <= idx < len(visible_commands):
            selected = visible_commands[idx]
            usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
            state.input = usage
            state.cursor_offset = len(state.input)
            state.composer_scroll_row = 0
            state.selected_slash_index = 0
            rerender()
            return True

    # Ctrl shortcuts
    if event.ctrl:
        if event.text == "u":  # Ctrl-U -> clear line
            state.input = ""
            state.cursor_offset = 0
            state.composer_scroll_row = 0
            state.selected_slash_index = 0
            rerender()
            return True

        if event.text == "a":  # Ctrl-A -> home / jump to top
            if not state.input:
                if _jump_transcript_to_edge(args, state, "top"):
                    rerender()
                return True
            state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "home")
            rerender()
            return True

        if event.text == "e":  # Ctrl-E -> end / jump to bottom
            if not state.input:
                if _jump_transcript_to_edge(args, state, "bottom"):
                    rerender()
                return True
            state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "end")
            rerender()
            return True

        if event.text == "p":  # Ctrl-P -> history up
            if _history_up(state):
                rerender()
            return True

        if event.text == "n":  # Ctrl-N -> history down
            if _history_down(state):
                rerender()
            return True

        if event.text == "o":  # Ctrl-O -> fold/unfold latest activity
            if _toggle_latest_activity_group(state):
                rerender()
            return True

        return False

    # Regular text input (accept any non-empty text, including multi-byte CJK/emoji)
    if not event.ctrl and event.text:
        state.input = state.input[: state.cursor_offset] + event.text + state.input[state.cursor_offset :]
        state.cursor_offset += len(event.text)
        state.selected_slash_index = 0
        state.history_index = len(state.history)
        rerender()
        return True

    return False


def _handle_normal_mode_wheel(
    args: TtyAppArgs,
    state: ScreenState,
    event: WheelEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle wheel events in normal mode for scrolling. Returns True if handled."""
    delta = 3 if event.direction == "up" else -3
    if _scroll_transcript_by(args, state, delta):
        if state.selection_dragging and state.transcript_selection is not None and state.selection_drag_pos is not None:
            _sync_transcript_selection_after_scroll(state, *state.selection_drag_pos)
        rerender()
        return True
    return False


def _is_ctrl_c(event: ParsedInputEvent) -> bool:
    if not isinstance(event, (KeyEvent, TextEvent)):
        return False
    if isinstance(event, KeyEvent) and event.shift:
        return False
    return event.ctrl and (
        (isinstance(event, KeyEvent) and event.name == "c")
        or (isinstance(event, TextEvent) and event.text.lower() == "c")
    )


def _is_copy_shortcut(event: ParsedInputEvent) -> bool:
    """Return True for Ctrl+C, Ctrl+Shift+C, Ctrl+Insert, or Alt/Meta+C."""
    if _is_ctrl_c(event):
        return True
    if isinstance(event, KeyEvent):
        return event.ctrl and event.name in {"c", "insert"}
    if isinstance(event, TextEvent):
        return event.meta and not event.ctrl and event.text.lower() == "c"
    return False


def _selected_text(state: ScreenState) -> str:
    """Return plain text for the active transcript or screen selection."""
    sel = state.transcript_selection
    if sel is not None and not sel.is_empty:
        lines = state.transcript_rendered_lines
        if not lines:
            return ""
        (start_line, _), (end_line, _) = sel.ordered()
        picked: list[str] = []
        for line_idx in range(max(0, start_line), min(end_line, len(lines) - 1) + 1):
            span = sel.columns_for_row(line_idx)
            if span is not None:
                end_col = min(span[1], state.transcript_content_cols) if state.transcript_content_cols > 0 else span[1]
                picked.append(slice_columns(strip_ansi(lines[line_idx]), span[0], end_col).rstrip())
        return "\n".join(picked).strip("\n")
    return state.frame_renderer.selected_text()


def _copy_selection(state: ScreenState) -> None:
    text = _selected_text(state)
    if text:
        copy_to_clipboard(text)
        state.selection_notice = f"Copied {len(text)} chars"


def _screen_to_transcript_cell(state: ScreenState, y: int, x: int) -> tuple[int, int] | None:
    """Map a 0-based screen cell to a ``(transcript_line, col)`` document cell."""
    if not state.transcript_window_rows or not state.transcript_rendered_lines:
        return None
    valid_lines = [idx for idx in state.transcript_window_rows if idx is not None]
    if not valid_lines:
        return None
    max_col = max(0, state.transcript_content_cols - 1)
    col = max(0, min(x, max_col))
    rel_y = y - state.transcript_top_row
    if rel_y < 0:
        return (valid_lines[0], 0)
    if rel_y >= len(state.transcript_window_rows):
        return (valid_lines[-1], max_col)
    line_idx = state.transcript_window_rows[rel_y]
    if line_idx is None:
        return (valid_lines[0], col)
    return (line_idx, col)


def _scroll_transcript_state(args: TtyAppArgs | None, state: ScreenState, delta: int) -> bool:
    if args is not None:
        return _scroll_transcript_by(args, state, delta)
    if state.transcript_view_height <= 0:
        return False
    max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
    next_offset = max(0, min(max_offset, state.transcript_scroll_offset + delta))
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    return True


def _sync_transcript_selection_after_scroll(state: ScreenState, y: int, x: int) -> None:
    if state.transcript_selection is None or state.transcript_view_height <= 0:
        return
    state.transcript_window_rows = _stream_window_rows(
        state.transcript_total_lines, state.transcript_scroll_offset, state.transcript_view_height
    )
    t_cell = _screen_to_transcript_cell(state, y, x)
    if t_cell is not None:
        state.transcript_selection.focus = t_cell


def _selection_autoscroll_delta(state: ScreenState, y: int) -> int:
    if state.transcript_view_height <= 0:
        return 0
    top = state.transcript_top_row
    bottom = top + state.transcript_view_height - 1
    if y <= top:
        return 2 if y < top else 1
    if y >= bottom:
        return -2 if y > bottom else -1
    return 0


def _tick_selection_autoscroll(args: TtyAppArgs, state: ScreenState, now: float) -> bool:
    """Continue scrolling the transcript while holding a drag on the top/bottom edge."""
    if (
        not state.selection_dragging
        or state.transcript_selection is None
        or state.selection_drag_pos is None
        or state.transcript_view_height <= 0
    ):
        return False
    if now - state.selection_autoscroll_at < 0.06:
        return False
    y, x = state.selection_drag_pos
    delta = _selection_autoscroll_delta(state, y)
    if not delta:
        return False
    if _scroll_transcript_state(args, state, delta):
        state.selection_autoscroll_at = now
        _sync_transcript_selection_after_scroll(state, y, x)
        return True
    return False


def _selection_scroll_deadline(state: ScreenState) -> float | None:
    if not state.selection_dragging or state.transcript_selection is None or state.selection_drag_pos is None:
        return None
    delta = _selection_autoscroll_delta(state, state.selection_drag_pos[0])
    maximum = state.transcript_total_lines - state.transcript_view_height
    if (delta > 0 and state.transcript_scroll_offset < maximum) or (delta < 0 and state.transcript_scroll_offset > 0):
        return state.selection_autoscroll_at + 0.06
    return None


def _clear_selection_state(state: ScreenState) -> None:
    state.frame_renderer.selection = None
    state.frame_renderer.row_highlights = None
    state.transcript_selection = None
    state.selection_dragging = False
    state.selection_drag_pos = None
    state.selection_notice = None


def _handle_scrollbar_mouse_event(state: ScreenState, event: MouseEvent, rerender: Callable[[], None]) -> bool:
    """Handle press/drag/release on the transcript scrollbar. Returns True if consumed."""
    rect = state.scrollbar_rect
    if state.scrollbar_dragging:
        if rect is not None and event.action in ("drag", "release"):
            _, sb_top, sb_height, _, thumb_height = rect
            max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
            new_offset = _scrollbar_offset_from_y(
                sb_top, sb_height, thumb_height, state.scrollbar_drag_offset, max_offset, event.y
            )
            state.transcript_scroll_offset = new_offset
            state.user_scrolled_away = new_offset > 0
        if event.action == "release":
            state.scrollbar_dragging = False
        rerender()
        return True

    if event.action != "press" or rect is None:
        return False
    sb_col, sb_top, sb_height, thumb_top, thumb_height = rect
    hit_col = event.x == sb_col or (state.agent_panel_start_col is None and event.x == sb_col + 1)
    if not (sb_top <= event.y < sb_top + sb_height and hit_col):
        return False
    state.selection_dragging = False
    state.selection_drag_pos = None
    rel_y = event.y - sb_top
    if thumb_top <= rel_y < thumb_top + thumb_height:
        state.scrollbar_drag_offset = rel_y - thumb_top
    else:
        state.scrollbar_drag_offset = thumb_height // 2
        max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
        new_offset = _scrollbar_offset_from_y(
            sb_top, sb_height, thumb_height, state.scrollbar_drag_offset, max_offset, event.y
        )
        state.transcript_scroll_offset = new_offset
        state.user_scrolled_away = new_offset > 0
    state.scrollbar_dragging = True
    rerender()
    return True


def _handle_selection_event(
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    args: TtyAppArgs | None = None,
) -> bool:
    """Drag to select text (across transcript scroll) and copy via shortcut. Returns True if consumed.

    Mouse capture (needed for wheel scrolling) stops the terminal from
    selecting text itself, so the app draws the selection and copies it on shortcut.
    """
    renderer = state.frame_renderer
    if isinstance(event, MouseEvent):
        if _handle_scrollbar_mouse_event(state, event, rerender):
            return True
        cell = (event.y, event.x)
        if event.action == "press":
            in_transcript = (
                bool(state.transcript_window_rows)
                and state.transcript_top_row <= event.y < state.transcript_top_row + len(state.transcript_window_rows)
                and 0 <= event.x < state.transcript_content_cols
            )
            t_cell = _screen_to_transcript_cell(state, event.y, event.x) if in_transcript else None
            if t_cell is not None:
                state.transcript_selection = Selection(anchor=t_cell, focus=t_cell)
                renderer.selection = None
            else:
                state.transcript_selection = None
                renderer.selection = Selection(anchor=cell, focus=cell)
            renderer.row_highlights = None
            state.selection_dragging = True
            state.selection_drag_pos = None
            state.selection_notice = None
        elif state.selection_dragging and state.transcript_selection is not None:
            if event.action == "drag":
                state.selection_drag_pos = cell
                delta = _selection_autoscroll_delta(state, event.y)
                if delta and _scroll_transcript_state(args, state, delta):
                    state.selection_autoscroll_at = _ui_clock()
                    _sync_transcript_selection_after_scroll(state, event.y, event.x)
                else:
                    t_cell = _screen_to_transcript_cell(state, event.y, event.x)
                    if t_cell is not None:
                        state.transcript_selection.focus = t_cell
            elif event.action == "release":
                t_cell = _screen_to_transcript_cell(state, event.y, event.x)
                if t_cell is not None:
                    state.transcript_selection.focus = t_cell
                state.selection_dragging = False
                state.selection_drag_pos = None
                if state.transcript_selection.is_empty:
                    state.transcript_selection = None
                    renderer.row_highlights = None
                    group_id = state.activity_header_rows.get(event.y)
                    if group_id is not None:
                        _toggle_activity_group(state, group_id, event.y)
        elif state.selection_dragging and renderer.selection is not None:
            renderer.selection.focus = cell
            if event.action == "drag":
                state.selection_drag_pos = cell
            elif event.action == "release":
                state.selection_dragging = False
                state.selection_drag_pos = None
                if renderer.selection.is_empty:
                    renderer.selection = None
                    if state.agent_panel_start_col is not None and event.x >= state.agent_panel_start_col:
                        action = state.agent_panel_actions.get(event.y)
                        if action and action[0] == "page":
                            state.agent_panel_offset = action[1]
                        elif action and action[0] == "detail" and state.session:
                            view = session_trace_view(state.session, trace_id=action[1])
                            _push_transcript_entry(state, kind="assistant", body=format_trace_view(view))
                        rerender()
                        return True
                    # A plain click on an activity header folds/unfolds it.
                    group_id = state.activity_header_rows.get(event.y)
                    if group_id is not None:
                        _toggle_activity_group(state, group_id, event.y)
        rerender()
        return True

    has_transcript_sel = state.transcript_selection is not None and not state.transcript_selection.is_empty
    has_screen_sel = renderer.selection is not None and not renderer.selection.is_empty
    has_selection = has_transcript_sel or has_screen_sel
    if not has_selection and state.selection_notice is None:
        return False
    if isinstance(event, WheelEvent):
        if state.transcript_selection is not None:
            return False
        _clear_selection_state(state)
        rerender()
        return False
    # Copy shortcut right after selecting copies without quitting.
    if _is_copy_shortcut(event) and has_selection:
        _copy_selection(state)
        state.selection_dragging = False
        rerender()
        return True
    if isinstance(event, KeyEvent) and event.name == "escape" and has_selection:
        _clear_selection_state(state)
        rerender()
        return True
    _clear_selection_state(state)
    rerender()
    return False


# ---------------------------------------------------------------------------
# Public API / backward-compatible exports for tests
# ---------------------------------------------------------------------------


def summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    """Generate a human-readable summary of tool input.

    Public wrapper around _summarize_tool_input for external callers.

    Args:
        tool_name: Name of the tool being called
        tool_input: Input dictionary passed to the tool

    Returns:
        Human-readable summary string for display in transcript
    """
    return _summarize_tool_input(tool_name, tool_input)


def summarize_tool_output(tool_name: str, output: str) -> str:
    """Summarize tool output for collapsed display.

    Picks the first meaningful line and truncates to 140 characters.

    Args:
        tool_name: Name of the tool (unused but kept for API consistency)
        output: Full tool output string

    Returns:
        Truncated summary suitable for collapsed tool display
    """
    return _summarize_collapsed_tool_body(output)


def _format_history(entries: list[str], limit: int = 20) -> str:
    """Format recent history entries with 1-based numbers."""
    start = max(0, len(entries) - limit)
    return "\n".join(f"{start + i + 1}. {entry}" for i, entry in enumerate(entries[start:]))


def _save_transcript(state_obj: Any, cwd: str, permissions: PermissionManager, output_path: str) -> str:
    """Save transcript entries to file. Returns the resolved path string."""
    from pepsicode.tui.transcript import format_transcript_text

    target = resolve_tool_path(ToolContext(cwd=cwd, permissions=permissions), output_path, "write")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(format_transcript_text(state_obj.transcript), encoding="utf-8")
    return str(target)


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


def _handle_feedback_mode_event(
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Handle events when in feedback mode (rejection guidance input)."""
    pending = state.pending_approval
    if not pending:
        return

    if isinstance(event, KeyEvent):
        if event.name == "escape":
            pending.feedback_mode = False
            pending.feedback_input = ""
            rerender()
            return
        if event.name == "return":
            approval_result.clear()
            approval_result["decision"] = "deny_with_feedback"
            approval_result["feedback"] = pending.feedback_input
            approval_event.set()
            rerender()
            return
        if event.name == "backspace":
            if pending.feedback_input:
                pending.feedback_input = pending.feedback_input[:-1]
                rerender()
            return

    if isinstance(event, TextEvent) and not event.ctrl:
        pending.feedback_input += event.text
        rerender()
