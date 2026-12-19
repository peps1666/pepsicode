"""Run streamed agent turns and display their progress and permission requests."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable
from functools import partial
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

_ERROR_HINTS = (
    (("not found", "no such file"), "💡 File not found. Try /ls to see available files"),
    (("permission", "denied"), "💡 Permission denied. Check file access rights"),
    (("syntax", "error"), "💡 Error occurred. Review the output and fix issues"),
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
            reps = tool_input.get("replacements")
            return f"patch_file{path_part} replacements={len(reps) if isinstance(reps, list) else 0}"
        if tool_name == "edit_file":
            return f"edit_file{path_part}"
        if tool_name == "read_file":
            extras = [f"{k}={tool_input[k]}" for k in ("offset", "limit") if tool_input.get(k) is not None]
            return f"read_file{path_part}{' ' + ' '.join(extras) if extras else ''}"
        if tool_name == "run_command":
            cmd = str(tool_input.get("command", "")).strip()
            if isinstance(raw_args := tool_input.get("args"), list):
                cmd = " ".join([cmd, *(str(a) for a in raw_args)]).strip()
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
    if isinstance(tool_input, dict) and isinstance(val := tool_input.get("path"), str) and val.strip():
        return val
    return None


def summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    from . import app

    return app._summarize_tool_input(tool_name, tool_input)


def summarize_tool_output(tool_name: str, output: str) -> str:
    return _summarize_collapsed_tool_body(output)


def _start_agent_turn(
    args: TtyAppArgs,
    state: ScreenState,
    rerender: Callable[[], None],
    input_text: str,
    prompt_message: ChatMessage | None,
) -> None:
    from . import app

    if state.pending_images:
        prompt_message = {
            "role": "user",
            "content": prompt_message["content"] if prompt_message and prompt_message.get("images") else input_text,
            "images": [*(prompt_message.get("images", []) if prompt_message else []), *state.pending_images],
        }
    images = prompt_message.get("images", []) if prompt_message else []
    app._push_transcript_entry(state, kind="user", body=f"{input_text} [图片 ×{len(images)}]" if images else input_text)
    state.transcript_scroll_offset, state.user_scrolled_away = 0, False
    state.status, state.is_busy, state.active_tool_count, state._spinner_last_tick_at = "Thinking...", True, 0, 0.0
    state.suppress_returned_input_ids.clear()
    state.cancellation_event.clear()
    rerender()
    pending_tool_entries: dict[tuple[str, str | None], list[int]] = defaultdict(list)
    agg_by_key: dict[str, AggregatedEditProgress] = {}
    agg_by_id: dict[int, AggregatedEditProgress] = {}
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

    def mark_and_render() -> None:
        state.session_changed.set()
        _reset_scroll_if_needed(state)
        rerender()

    def finish_thinking() -> None:
        with state.stream_lock:
            if state.thinking_entry_id is None:
                return
            if (entry := _merge_stream_fragments(state, state.thinking_entry_id)) is not None:
                entry.status = None
                if entry.startedAt is not None and entry.durationMs is None:
                    entry.durationMs = max(0, int(round((app.time.monotonic() - entry.startedAt) * 1000)))
            state.thinking_entry_id = None
        state.session_changed.set()
        rerender()

    def on_token(token: StreamToken) -> None:
        if token.type == "usage":
            state.latest_usage = token.usage
            rerender()
        elif token.type == "thinking":
            if token.content:
                with state.stream_lock:
                    if state.thinking_entry_id is None:
                        state.thinking_entry_id = app._push_transcript_entry(
                            state,
                            kind="thinking",
                            body=token.content,
                            status="running",
                            startedAt=app.time.monotonic(),
                        )
                    else:
                        state.stream_fragments.setdefault(state.thinking_entry_id, []).append(token.content)
                mark_and_render()
            if token.thinking_block is not None:
                finish_thinking()
        elif token.type == "text":
            finish_thinking()
            with state.stream_lock:
                if state.streaming_entry_id is None:
                    state.streaming_entry_id = app._push_transcript_entry(state, kind="assistant", body=token.content)
                elif token.content:
                    state.stream_fragments.setdefault(state.streaming_entry_id, []).append(token.content)
            mark_and_render()

    def finish_assistant_message(content: str, *, is_error: bool) -> None:
        finish_thinking()
        status = "error" if is_error else None
        with state.stream_lock:
            if state.streaming_entry_id is not None:
                state.stream_fragments.pop(state.streaming_entry_id, None)
                if (entry := _stream_entry(state, state.streaming_entry_id)) is not None:
                    entry.body, entry.status = content, status
                state.streaming_entry_id = None
            else:
                app._push_transcript_entry(state, kind="assistant", body=content, status=status)
        mark_and_render()

    def on_progress_message(content: str) -> None:
        finish_thinking()
        with state.stream_lock:
            if state.streaming_entry_id is not None:
                if (entry := _merge_stream_fragments(state, state.streaming_entry_id)) is not None:
                    entry.kind = "progress"
                state.streaming_entry_id = None
            else:
                app._push_transcript_entry(state, kind="progress", body=content)
        mark_and_render()

    def on_tool_start(tool_name: str, tool_input: Any, call_id: str | None = None) -> None:
        finish_thinking()
        state.status, state.active_tool = f"Running {tool_name}...", tool_name
        state.active_tool_count += 1
        state.tool_start_time = app.time.monotonic()
        target_path = _extract_path_from_tool_input(tool_input)
        summary = app._summarize_tool_input(tool_name, tool_input)
        if _is_file_edit_tool(tool_name) and target_path is not None:
            key = f"{tool_name}:{target_path}"
            if existing := agg_by_key.get(key):
                existing.total += 1
                existing.last_output = summary
                entry_id = existing.entry_id
                _update_tool_entry(
                    state,
                    entry_id,
                    "error" if existing.errors > 0 else "running",
                    f"Aggregated {tool_name} for {target_path}\nCompleted: {existing.completed}/{existing.total}",
                )
            else:
                entry_id = app._push_transcript_entry(
                    state, kind="tool", toolName=tool_name, status="running", body=summary
                )
                progress = app.AggregatedEditProgress(
                    entry_id=entry_id,
                    tool_name=tool_name,
                    path=target_path,
                    total=1,
                    completed=0,
                    errors=0,
                    last_output=summary,
                )
                agg_by_key[key] = agg_by_id[entry_id] = progress
        else:
            entry_id = app._push_transcript_entry(
                state, kind="tool", toolName=tool_name, status="running", body=summary, callId=call_id
            )
        pending_tool_entries[tool_name, call_id].append(entry_id)
        _reset_scroll_if_needed(state)
        rerender()

    def on_tool_result(tool_name: str, output: str, is_error: bool, call_id: str | None = None) -> None:
        pending = pending_tool_entries.get((tool_name, call_id), [])
        entry_id = pending.pop(0) if pending else None
        if entry_id is not None:
            agg = agg_by_id.get(entry_id)
            if agg and agg.tool_name == tool_name:
                agg.completed += 1
                agg.errors += int(is_error)
                agg.last_output = output
                done = agg.completed >= agg.total
                status = "error" if agg.errors > 0 else ("success" if done else "running")
                if done:
                    state.recent_tools.append(
                        {"name": f"{tool_name} x{agg.total}", "status": "error" if agg.errors > 0 else "success"}
                    )
                    body = f"Aggregated {tool_name} for {agg.path}\nOperations: {agg.total}, errors: {agg.errors}\nLast result: {agg.last_output}"
                    app._finish_tool_entry(state, entry_id, status, body)
                    agg_by_id.pop(entry_id, None)
                    agg_by_key.pop(f"{tool_name}:{agg.path}", None)
                else:
                    _update_tool_entry(
                        state,
                        entry_id,
                        status,
                        f"Aggregated {tool_name} for {agg.path}\nCompleted: {agg.completed}/{agg.total}",
                    )
            else:
                with state.stream_lock:
                    if (entry := _stream_entry(state, entry_id)) is not None:
                        entry.traceId = extract_trace_id(tool_name, output)
                state.recent_tools.append({"name": tool_name, "status": "error" if is_error else "success"})
                display_output = output
                if is_error:
                    low = output.lower()
                    hint = next((msg for keys, msg in _ERROR_HINTS if any(k in low for k in keys)), None)
                    display_output = f"ERROR: {output}\n\n{hint}" if hint else f"ERROR: {output}"
                app._finish_tool_entry(state, entry_id, "error" if is_error else "success", display_output)
        state.active_tool = None
        remaining = sum(len(v) for v in pending_tool_entries.values())
        state.active_tool_count = remaining
        state.status = f"{remaining} tool(s) still running..." if remaining > 0 else None
        _reset_scroll_if_needed(state)
        rerender()

    args.permissions.begin_turn()

    def on_input_queue(update: dict) -> None:
        state.session_changed.set()
        state.pending_inputs = update["pending"]
        for item in update["delivered"]:
            app._push_transcript_entry(state, kind="user", body=item.get("display_content") or item["content"])
        with state.stream_lock:
            state.returned_inputs.extend(
                it.get("display_content") or it["content"]
                for it in update["returned"]
                if it.get("id") not in state.suppress_returned_input_ids
            )
        rerender()

    def start_input_queue() -> None:
        record_messages(state.session, args.messages)
        state.input_queue.bind_session(state.session)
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

    agent_result: dict = {"messages": None}
    agent_thread_lock = threading.Lock()

    def _run_agent_background():
        try:
            if input_queue_started is not None:
                input_queue_started.result()
            with recording_session(state.session):
                next_messages = app.run_verified_turn(
                    runtime=args.runtime,
                    runner=app.run_agent_turn_stream,
                    input_queue=state.input_queue,
                    model=args.model,
                    tools=args.tools,
                    messages=list(args.messages),
                    cwd=args.cwd,
                    permissions=args.permissions,
                    on_token=on_token,
                    on_tool_start=on_tool_start,
                    on_tool_result=on_tool_result,
                    on_tool_event=on_tool_event,
                    on_assistant_message=partial(finish_assistant_message, is_error=False),
                    on_error_message=partial(finish_assistant_message, is_error=True),
                    on_progress_message=on_progress_message,
                    context_manager=args.context_manager,
                    cost_tracker=state.cost_tracker,
                    on_usage=on_usage,
                    hook_engine=args.hook_engine,
                    memory=args.memory,
                    cancellation_event=state.cancellation_event,
                )
            if args.context_manager:
                args.context_manager.messages = [dict(m) for m in next_messages]
            with agent_thread_lock:
                agent_result["messages"] = next_messages
        except Exception as e:
            message = f"Task failed: {e}"
            app._push_transcript_entry(state, kind="assistant", body=message, status="error")
            agent_result["messages"] = [*args.messages, {"role": "assistant", "content": message, "isError": True}]
        finally:
            state.input_queue.close()
            args.permissions.end_turn()
            if args.context_manager:
                try:
                    from pepsicode.context.context_manager import save_context_state

                    save_context_state(args.context_manager)
                except Exception:
                    pass
            _flush_stream_fragments(state)
            state.active_tool, state.active_tool_count, state._spinner_last_tick_at, state.status = None, 0, 0.0, None
            with state.stream_lock:
                state.streaming_entry_id = None
            finish_thinking()
            _drain_tty_hook_notifications(args, state)
            with agent_thread_lock:
                state.is_busy = False
                agent_result["done"] = True
            rerender()

    state.agent_thread = threading.Thread(target=_run_agent_background, daemon=True)
    state.agent_lock, state.agent_result = agent_thread_lock, agent_result
    state.agent_thread.start()


def _create_permission_prompt_handler(
    state: ScreenState, rerender: Callable[[], None], approval_event: threading.Event, approval_result: dict[str, Any]
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    from . import app

    def _permission_prompt_handler(request: dict[str, Any]) -> dict[str, Any]:
        from pepsicode.execution.runtime import current_scope

        scope = current_scope()
        approval_event.clear()
        state.pending_approval = app.PendingApproval(request=request, resolve=lambda r: None)
        rerender()

        def cancelled() -> bool:
            if scope:
                scope.check_cancelled()
            return state.cancellation_event.is_set()

        try:
            while not approval_event.wait(0.05):
                if cancelled():
                    return {"decision": "deny_once"}
            return {"decision": "deny_once"} if cancelled() else approval_result.copy()
        finally:
            state.pending_approval = None
            rerender()

    return _permission_prompt_handler
