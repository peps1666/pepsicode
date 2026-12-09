"""Run streamed agent turns and display their progress and permission requests."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from pepsicode.agents.status import extract_trace_id
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION
from pepsicode.core.session import create_new_session
from pepsicode.core.session_tree import record_messages, recording_session
from pepsicode.types import ChatMessage, StreamToken

from .state import (
    AggregatedEditProgress,
    ScreenState,
    TtyAppArgs,
    _drain_tty_hook_notifications,
    _flush_stream_fragments,
    _merge_stream_fragments,
    _queue_ui_write,
    _reset_scroll_if_needed,
    _stream_entry,
    _summarize_collapsed_tool_body,
    _update_tool_entry,
)


def _collect_agent_result(args: TtyAppArgs, state: ScreenState) -> bool:
    from . import app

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
        app._snapshot_session(args, state)
    if state.autosave:
        state.autosave.mark_dirty()
    return True


def _restore_returned_inputs(state: ScreenState) -> None:
    with state.stream_lock:
        returned, state.returned_inputs = state.returned_inputs, []
    if returned:
        state.input = "\n\n".join([*returned, *([state.input] if state.input else [])])
        state.cursor_offset = len(state.input)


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


def summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    """Generate a human-readable summary of tool input.

    Public wrapper around _summarize_tool_input for external callers.

    Args:
        tool_name: Name of the tool being called
        tool_input: Input dictionary passed to the tool

    Returns:
        Human-readable summary string for display in transcript
    """
    from . import app

    return app._summarize_tool_input(tool_name, tool_input)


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


def _start_agent_turn(
    args: TtyAppArgs,
    state: ScreenState,
    rerender: Callable[[], None],
    input_text: str,
    prompt_message: ChatMessage | None,
) -> None:
    """Start a streaming turn and route its updates to the terminal state."""
    from . import app

    if state.pending_images:
        prompt_message = {
            "role": "user",
            "content": prompt_message["content"] if prompt_message and prompt_message.get("images") else input_text,
            "images": [*(prompt_message.get("images", []) if prompt_message else []), *state.pending_images],
        }
    images = prompt_message.get("images", []) if prompt_message else []
    display_input = f"{input_text} [图片 ×{len(images)}]" if images else input_text
    app._push_transcript_entry(state, kind="user", body=display_input)
    state.transcript_scroll_offset = 0
    state.user_scrolled_away = False
    state.status = "Thinking..."
    state.is_busy = True
    state.active_tool_count = 0
    state._spinner_last_tick_at = 0.0
    state.cancellation_event.clear()

    rerender()

    pending_tool_entries: dict[tuple[str, str | None], list[int]] = defaultdict(list)
    aggregated_edit_by_key: dict[str, AggregatedEditProgress] = {}
    aggregated_edit_by_entry_id: dict[int, AggregatedEditProgress] = {}

    # Migrate old sessions once; subsequent turns keep the stable prompt.
    if not args.messages or args.messages[0].get("_prompt_format") != PROMPT_FORMAT_VERSION:
        system = {
            "role": "system",
            "_prompt_format": PROMPT_FORMAT_VERSION,
            "content": app.build_session_prompt(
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
                        state.thinking_entry_id = app._push_transcript_entry(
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
                    state.streaming_entry_id = app._push_transcript_entry(state, kind="assistant", body=token.content)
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
                app._push_transcript_entry(state, kind="assistant", body=content, status=status)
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
                app._push_transcript_entry(state, kind="progress", body=content)
        state.session_changed.set()
        _reset_scroll_if_needed(state)
        rerender()

    def on_tool_start(tool_name: str, tool_input: Any, call_id: str | None = None) -> None:
        finish_thinking()
        state.status = f"Running {tool_name}..."
        state.active_tool = tool_name
        state.active_tool_count += 1
        state.tool_start_time = app.time.monotonic()  # Record tool start time

        target_path = _extract_path_from_tool_input(tool_input)
        can_aggregate = _is_file_edit_tool(tool_name) and target_path is not None

        if can_aggregate:
            key = f"{tool_name}:{target_path}"
            existing = aggregated_edit_by_key.get(key)
            if existing:
                existing.total += 1
                existing.last_output = app._summarize_tool_input(tool_name, tool_input)
                entry_id = existing.entry_id
                _update_tool_entry(
                    state,
                    entry_id,
                    "error" if existing.errors > 0 else "running",
                    f"Aggregated {tool_name} for {target_path}\nCompleted: {existing.completed}/{existing.total}",
                )
            else:
                entry_id = app._push_transcript_entry(
                    state,
                    kind="tool",
                    toolName=tool_name,
                    status="running",
                    body=app._summarize_tool_input(tool_name, tool_input),
                )
                progress = app.AggregatedEditProgress(
                    entry_id=entry_id,
                    tool_name=tool_name,
                    path=target_path or "",
                    total=1,
                    completed=0,
                    errors=0,
                    last_output=app._summarize_tool_input(tool_name, tool_input),
                )
                aggregated_edit_by_key[key] = progress
                aggregated_edit_by_entry_id[entry_id] = progress
        else:
            entry_id = app._push_transcript_entry(
                state,
                kind="tool",
                toolName=tool_name,
                status="running",
                body=app._summarize_tool_input(tool_name, tool_input),
                callId=call_id,
            )

        pending_tool_entries[tool_name, call_id].append(entry_id)
        _reset_scroll_if_needed(state)
        rerender()

    def on_tool_result(tool_name: str, output: str, is_error: bool, call_id: str | None = None) -> None:
        pending = pending_tool_entries.get((tool_name, call_id), [])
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
                    app._finish_tool_entry(state, entry_id, status, body)
                    aggregated_edit_by_entry_id.pop(entry_id, None)
                    aggregated_edit_by_key.pop(f"{tool_name}:{aggregated.path}", None)
                else:
                    _update_tool_entry(state, entry_id, status, body)
            else:
                with state.stream_lock:
                    entry = _stream_entry(state, entry_id)
                    if entry is not None:
                        entry.traceId = extract_trace_id(tool_name, output)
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

                app._finish_tool_entry(state, entry_id, "error" if is_error else "success", display_output)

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
            app._push_transcript_entry(state, kind="user", body=item.get("display_content") or item["content"])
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
        if event not in {"tool/call", "tool/result"}:
            return
        if data.get("trace_id"):
            rerender()
            return
        with state.stream_lock:
            call_id = data.get("call_id") or None
            if event == "tool/call":
                on_tool_start(data["tool"], data["input"], call_id)
            else:
                on_tool_result(data["tool"], data["output"], data["is_error"], call_id)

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
                next_messages = app.run_verified_turn(
                    runtime=args.runtime,
                    runner=app.run_agent_turn_stream,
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
            app._push_transcript_entry(state, kind="assistant", body=message, status="error")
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


def _create_permission_prompt_handler(
    state: ScreenState,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    from . import app

    def _permission_prompt_handler(request: dict[str, Any]) -> dict[str, Any]:
        from pepsicode.execution.runtime import current_scope

        scope = current_scope()
        approval_event.clear()
        state.pending_approval = app.PendingApproval(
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

    return _permission_prompt_handler
