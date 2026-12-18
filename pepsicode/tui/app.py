from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from typing import Any

from pepsicode.core.session import save_session
from pepsicode.hooks import HookEngine, HookEvent
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.permissions import PermissionManager
from pepsicode.runtime_bootstrap import create_context_manager
from pepsicode.tooling import ToolRegistry
from pepsicode.tui.chrome import _cached_terminal_size, invalidate_terminal_size_cache
from pepsicode.tui.idle_sharks import FRAME_INTERVAL
from pepsicode.tui.input_parser import TerminalInputDecoder
from pepsicode.tui.screen import enter_alternate_screen, exit_alternate_screen, hide_cursor, show_cursor
from pepsicode.types import ChatMessage, ModelAdapter

from .commands import _handle_input
from .legacy_renderer import _render_screen
from .selection import _selection_scroll_deadline, _tick_selection_autoscroll
from .state import (
    TtyAppArgs,
    _autosave_if_due,
    _drain_input_writes,
    _emit_tty_hook,
    _initialize_screen_state,
    _session_memory,
    _snapshot_session,
    _sync_session_permissions,
)
from .terminal_io import _prepare_terminal_output, _RawModeContext, _read_ready_input, _TerminalWakeup
from .turn_runner import _collect_agent_result, _create_permission_prompt_handler

_get_terminal_size = _cached_terminal_size


def _expand_exports(groups: tuple[tuple[str, str], ...]) -> dict[str, str]:
    return {name: mod for mod, names in groups for name in names.split()}


_LAZY_EXPORTS = _expand_exports(
    (
        (".commands", "_enqueue_tty_input _format_history _save_transcript"),
        (
            ".events",
            "_handle_event _handle_normal_mode_event _handle_normal_mode_key _handle_normal_mode_navigation "
            "_handle_normal_mode_return _handle_normal_mode_wheel _handle_pending_approval_key "
            "_handle_pending_approval_wheel _handle_settings_picker_event _handle_up_arrow _open_settings_picker "
            "_resume_session_by_id _session_rows_for_picker _toggle_pending_approval_expand",
        ),
        (".legacy_renderer", "_render_prompt_panel"),
        (".selection", "_handle_selection_event _scroll_transcript_by"),
        (
            ".state",
            "AggregatedEditProgress PendingApproval ScreenState _apply_tool_result_visual_state _finish_tool_entry "
            "_initialize_tty_session_permissions _mark_unfinished_tools _push_transcript_entry _queue_ui_write "
            "_restore_session_into_state _restore_transcript_entry",
        ),
        (
            ".stream_renderer",
            "_BUSY_SPINNER_INTERVAL _build_stream_transcript_lines _draw_home_foreground _get_stream_max_scroll_offset "
            "_home_sharks_animating _home_sharks_enabled _home_sharks_tick_due _layout_stream_transcript "
            "_permission_mode_label _render_home_screen _render_resume_picker_lines _render_stream_input "
            "_render_stream_screen _render_stream_transcript _render_usage_status _screen_trace_view _tick_busy_spinner",
        ),
        (".terminal_io", "_win_read_one_key"),
        (".turn_runner", "_summarize_tool_input summarize_tool_input summarize_tool_output"),
        ("pepsicode.agents.status", "session_trace_view"),
        ("pepsicode.branding", "terminal_mark"),
        ("pepsicode.context.history", "save_history_entries"),
        ("pepsicode.context.prompt", "build_session_prompt"),
        ("pepsicode.core.agent_loop", "run_agent_turn_stream"),
        ("pepsicode.core.verification", "run_verified_turn"),
        ("pepsicode.llm.mock_model", "MockModelAdapter"),
        ("pepsicode.tools", "create_default_tool_registry"),
        ("pepsicode.tui.chrome", "ACCENT BRIGHT_CYAN"),
        ("pepsicode.tui.clipboard", "copy_to_clipboard"),
        ("pepsicode.tui.clipboard_image", "read_clipboard_image"),
        ("pepsicode.tui.input_parser", "KeyEvent"),
        ("pepsicode.tui.markdown", "render_markdownish"),
    )
)


def _ui_clock() -> float:
    return time.perf_counter()


class _ThrottledRenderer:
    __slots__ = ("_render_fn", "_min_interval", "_pending", "_last_render_time", "_lock", "_wake")

    def __init__(
        self, render_fn: Callable[[], None], min_interval: float = 0.016, *, wake: Callable[[], None] | None = None
    ) -> None:
        self._render_fn, self._min_interval, self._pending, self._last_render_time = render_fn, min_interval, False, 0.0
        self._lock, self._wake = threading.Lock(), wake

    def request(self) -> None:
        with self._lock:
            first, self._pending = not self._pending, True
        if first and self._wake is not None:
            self._wake()

    def deadline(self, *, include_idle: bool = False) -> float | None:
        with self._lock:
            return self._last_render_time + self._min_interval if self._pending or include_idle else None

    def flush(self, idle_render: Callable[[], None] | None = None) -> None:
        now = _ui_clock()
        with self._lock:
            render = self._render_fn if self._pending else idle_render
            if render is None or now < self._last_render_time + self._min_interval:
                return
            self._pending, self._last_render_time = False, now
        render()

    def force(self) -> None:
        with self._lock:
            self._pending, self._last_render_time = False, _ui_clock()
        self._render_fn()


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
    context_manager: Any | None = None,
) -> list[ChatMessage]:
    from . import app

    args = TtyAppArgs(
        runtime=runtime,
        tools=tools,
        model=model,
        messages=messages,
        cwd=cwd,
        permissions=permissions,
        context_manager=create_context_manager(runtime, model) if context_manager is None else context_manager,
        cost_tracker=cost_tracker,
        trace_manager=trace_manager,
        hook_engine=hook_engine,
        memory=memory if memory is not None else _session_memory(cwd),
    )
    if (state := _initialize_screen_state(args, resume_session, list_sessions_only)) is None:
        return messages
    approval_event, approval_result, original_prompt = threading.Event(), {}, permissions.prompt
    wakeup = _TerminalWakeup()
    throttled = _ThrottledRenderer(lambda: _render_screen(args, state), wake=wakeup.notify)
    rerender = throttled.request
    permissions.prompt = _create_permission_prompt_handler(state, rerender, approval_event, approval_result)
    input_decoder, should_exit, resized = TerminalInputDecoder(), False, False
    last_session_rev = last_agent_state = _prev_sigwinch = None
    _prepare_terminal_output()
    enter_alternate_screen()
    hide_cursor()
    if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
        import signal as _signal

        def _on_sigwinch(_signum: int, _frame: Any) -> None:
            nonlocal resized
            resized = True
            wakeup.notify()

        try:
            _prev_sigwinch = _signal.signal(_signal.SIGWINCH, _on_sigwinch)
        except (OSError, ValueError):
            _prev_sigwinch = None
    state.io_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tui-io")
    state.io_wake = wakeup.notify
    try:
        throttled.force()
        last_size = _get_terminal_size()
        resize_poll, next_size_check = sys.platform == "win32" or _prev_sigwinch is None, _ui_clock() + 0.1
        with _RawModeContext():
            while not should_exit:
                now = _ui_clock()
                if state.session:
                    todos = state.session.task_control.get("todos", [])
                    todo_sig = tuple((i.get("id"), i.get("status"), i.get("content")) for i in todos)
                    rev = (state.session.session_id, state.session.agent_traces.sequence, todo_sig)
                    if rev != last_session_rev:
                        if last_session_rev is not None and rev[0] == last_session_rev[0]:
                            state.session_changed.set()
                        last_session_rev = rev
                    agent_state = (rev, int(now) if state.agent_panel_live_ids else 0)
                    if agent_state != last_agent_state:
                        last_agent_state = agent_state
                        rerender()
                if resized or wakeup.resized or (resize_poll and now >= next_size_check):
                    resized = wakeup.resized = False
                    invalidate_terminal_size_cache()
                    next_size_check = now + 0.1
                    if (size := _get_terminal_size()) != last_size:
                        last_size = size
                        throttled.force()
                if _drain_input_writes(state):
                    rerender()
                if _collect_agent_result(args, state):
                    plan_followup = args.permissions.consume_plan_followup()
                    _sync_session_permissions(args, state, mark_dirty=True)
                    if plan_followup and not state.is_busy:
                        _handle_input(args, state, rerender, submitted_raw_input=plan_followup)
                prev_save = state.autosave_pending
                autosave_wait = _autosave_if_due(args, state)
                if state.autosave_pending is not None and state.autosave_pending is not prev_save:
                    state.autosave_pending.add_done_callback(lambda _: wakeup.notify())
                if (
                    app._tick_busy_spinner(state, now)
                    or _tick_selection_autoscroll(args, state, now)
                    or state.trace_refresh_deferred
                ):
                    throttled.request()
                throttled.flush(
                    (lambda: app._draw_home_foreground(state)) if app._home_sharks_tick_due(args, state, now) else None
                )
                render_dl, sel_dl = throttled.deadline(), _selection_scroll_deadline(state)
                deadlines = [
                    v
                    for v in (
                        render_dl,
                        next_size_check if resize_poll else None,
                        now + autosave_wait if autosave_wait is not None else None,
                        sel_dl,
                    )
                    if v is not None
                ]
                if state.is_busy and state.pending_approval is None:
                    deadlines.append(state._spinner_last_tick_at + app._BUSY_SPINNER_INTERVAL)
                if state.agent_panel_live_ids:
                    deadlines.append(math.floor(now) + 1)
                    if state.session and state.session.task_control.get("orchestration"):
                        deadlines.append(now + 0.25)
                sharks_anim = app._home_sharks_animating(args, state)
                if sharks_anim and (slot := throttled.deadline(include_idle=True)) is not None:
                    last = state.home_sharks.last_frame_at
                    deadlines.append(max(now if last is None else last + FRAME_INTERVAL, slot))
                timeout = max(0.0, min(deadlines) - _ui_clock()) if deadlines else None
                if not wakeup.wait(
                    timeout, active=state.is_busy or sharks_anim or render_dl is not None or sel_dl is not None
                ):
                    continue
                if (chunk := _read_ready_input()) is None:
                    should_exit = True
                    continue
                if not chunk:
                    continue
                for event in input_decoder.feed(chunk):
                    try:
                        app._handle_event(args, state, event, rerender, approval_event, approval_result)
                    except SystemExit:
                        should_exit = True
                        break
                    except Exception as e:
                        logging.debug("Event handling error: %s", e, exc_info=True)
                if not should_exit and throttled.deadline() is not None:
                    throttled.force()
    finally:
        if state.is_busy:
            state.cancellation_event.set()
            approval_event.set()
            if state.agent_thread is not None:
                state.agent_thread.join(timeout=2)
        _collect_agent_result(args, state)
        if _prev_sigwinch is not None and sys.platform != "win32":
            import signal as _signal

            _signal.signal(_signal.SIGWINCH, _prev_sigwinch)
        show_cursor()
        exit_alternate_screen()
        permissions.prompt = original_prompt
        wakeup.close()
        try:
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
            state.io_worker = state.io_wake = None
        if state.session:
            _emit_tty_hook(
                args,
                HookEvent.SESSION_SAVE,
                data={"session_id": state.session.session_id, "message_count": len(args.messages)},
            )
            if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
                print(
                    f"\nSession saved: {state.session.session_id[:8]} (resume with: python -m pepsicode.main --resume {state.session.session_id})"
                )
    return args.messages


def __getattr__(name: str) -> Any:
    if name == "__all__":
        return [key for key in __dir__() if not key.startswith("_")]
    if (mod := _LAZY_EXPORTS.get(name)) is not None:
        value = getattr(import_module(mod, __package__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
