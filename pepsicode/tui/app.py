"""Run the full-screen terminal application and expose its historical import surface."""

from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pepsicode.core.session import save_session
from pepsicode.hooks import HookEngine, HookEvent
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.model_settings import update_context_window
from pepsicode.permissions import PermissionManager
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
)
from .terminal_io import _prepare_terminal_output, _RawModeContext, _read_ready_input, _TerminalWakeup
from .turn_runner import _collect_agent_result, _create_permission_prompt_handler

_get_terminal_size = _cached_terminal_size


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

    # The renderer and event dispatcher use the compatibility namespace, so
    # resolve the entry points after the app module has initialized.
    from . import app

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

    state = _initialize_screen_state(args, resume_session, list_sessions_only)
    if state is None:
        return messages

    # Wire up permission prompt handler
    approval_event = threading.Event()
    approval_result: dict[str, Any] = {}

    original_permission_prompt = permissions.prompt
    wakeup = _TerminalWakeup()
    throttled = _ThrottledRenderer(lambda: _render_screen(args, state), wake=wakeup.notify)

    def rerender() -> None:
        throttled.request()

    permissions.prompt = _create_permission_prompt_handler(state, rerender, approval_event, approval_result)
    input_decoder = TerminalInputDecoder()
    should_exit = False
    last_session_revision = None

    _prepare_terminal_output()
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

                busy_tick = app._tick_busy_spinner(state, now)
                selection_tick = _tick_selection_autoscroll(args, state, now)
                if busy_tick or selection_tick or state.trace_refresh_deferred:
                    throttled.request()
                sharks_due = app._home_sharks_tick_due(args, state, now)
                throttled.flush((lambda: app._draw_home_foreground(state)) if sharks_due else None)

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
                    deadlines.append(state._spinner_last_tick_at + app._BUSY_SPINNER_INTERVAL)
                if state.is_busy and state.session and state.session.agent_traces.has_records():
                    deadlines.append(math.floor(now) + 1)
                sharks_animating = app._home_sharks_animating(args, state)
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

                chunk = _read_ready_input()
                if chunk is None:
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


def __getattr__(name: str) -> Any:
    if name == "__all__":
        return [key for key in __dir__() if not key.startswith("_")]
    if not name.startswith("__"):
        # Preserve old imports and the module attributes that callers patch.
        # Components resolve those attributes at the call site.
        from . import _app_exports

        if name in vars(_app_exports):
            value = vars(_app_exports)[name]
            globals()[name] = value
            return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    from . import _app_exports

    return sorted(set(globals()) | {key for key in vars(_app_exports) if not key.startswith("__")})
