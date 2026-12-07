"""Run a streaming agent turn and apply its callbacks to TUI state."""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from typing import Any, Literal

from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.session import create_new_session
from pepsicode.core.session_tree import record_messages, recording_session
from pepsicode.tui.state_helpers import (
    AggregatedEditProgress,
    ScreenState,
    TtyAppArgs,
    _drain_tty_hook_notifications,
    _push_transcript_entry,
)
from pepsicode.tui.transcript_state import (
    _extract_path_from_tool_input,
    _finish_tool_entry,
    _is_file_edit_tool,
    _reset_scroll_if_needed,
    _summarize_tool_input,
    _update_tool_entry,
)
from pepsicode.types import ChatMessage, StreamToken


class _TurnTranscript:
    """Apply callbacks from one agent turn to the TUI transcript and status."""

    def __init__(self, state: ScreenState, rerender: Callable[[], None]) -> None:
        self.state = state
        self.rerender = rerender
        self.pending_tool_entries: dict[str, list[int]] = defaultdict(list)
        self.aggregated_edit_by_key: dict[str, AggregatedEditProgress] = {}
        self.aggregated_edit_by_entry_id: dict[int, AggregatedEditProgress] = {}

    def finish_thinking(self) -> None:
        """Mark the reasoning entry being streamed as complete."""
        if self.state.thinking_entry_id is None:
            return
        for entry in self.state.transcript:
            if entry.id == self.state.thinking_entry_id:
                entry.status = None
                break
        self.state.thinking_entry_id = None
        self.rerender()

    def on_token(self, token: StreamToken) -> None:
        """Handle a single streaming token from the model.

        Creates or updates a transcript entry in real-time so the user sees
        the response being generated character-by-character.
        """
        if token.type == "usage":
            self.state.latest_usage = token.usage
            self.rerender()
        elif token.type == "thinking":
            if token.content:
                if self.state.thinking_entry_id is None:
                    self.state.thinking_entry_id = _push_transcript_entry(
                        self.state, kind="thinking", body=token.content, status="running"
                    )
                else:
                    for entry in self.state.transcript:
                        if entry.id == self.state.thinking_entry_id:
                            entry.body += token.content
                            break
                _reset_scroll_if_needed(self.state)
                self.rerender()
            if token.thinking_block is not None:
                self.finish_thinking()
        elif token.type == "text":
            self.finish_thinking()
            self.state.streaming_text += token.content
            if self.state.streaming_entry_id is None:
                # Create a new transcript entry for the streaming output.
                self.state.streaming_entry_id = _push_transcript_entry(
                    self.state,
                    kind="assistant",
                    body=self.state.streaming_text,
                )
            else:
                # Update the existing entry in-place.
                for entry in self.state.transcript:
                    if entry.id == self.state.streaming_entry_id:
                        entry.body = self.state.streaming_text
                        break
            _reset_scroll_if_needed(self.state)
            self.rerender()

        elif token.type == "done":
            # Don't clear streaming state here -- let on_assistant_message
            # or on_progress_message finalize it to avoid duplicate entries.
            pass

    def on_assistant_message(self, content: str) -> None:
        self.finish_assistant_message(content, is_error=False)

    def on_error_message(self, content: str) -> None:
        self.finish_assistant_message(content, is_error=True)

    def finish_assistant_message(self, content: str, *, is_error: bool) -> None:
        if self.state.streaming_entry_id is not None:
            # Streaming already displayed this content in a transcript entry.
            # Update the entry body (idempotent for normal flow, overwrites
            # partial content on error paths) and finalize streaming state.
            for entry in self.state.transcript:
                if entry.id == self.state.streaming_entry_id:
                    entry.body = content
                    entry.status = "error" if is_error else None
                    break
            self.state.streaming_entry_id = None
            self.state.streaming_text = ""
        else:
            # No streaming happened (error path, etc.) -- push a new entry.
            _push_transcript_entry(self.state, kind="assistant", body=content, status="error" if is_error else None)
        _reset_scroll_if_needed(self.state)
        self.rerender()

    def on_progress_message(self, content: str) -> None:
        if self.state.streaming_entry_id is not None:
            # Streaming created an "assistant" entry for text before tool calls.
            # Convert it to "progress" kind so the display is consistent.
            for entry in self.state.transcript:
                if entry.id == self.state.streaming_entry_id:
                    entry.kind = "progress"
                    break
            self.state.streaming_entry_id = None
            self.state.streaming_text = ""
        else:
            _push_transcript_entry(self.state, kind="progress", body=content)
        _reset_scroll_if_needed(self.state)
        self.rerender()

    def on_tool_start(self, tool_name: str, tool_input: Any) -> None:
        from pepsicode.tui import app

        self.finish_thinking()
        self.state.status = f"Running {tool_name}..."
        self.state.active_tool = tool_name
        self.state.active_tool_count += 1
        self.state.tool_start_time = app.time.monotonic()  # Record tool start time

        target_path = _extract_path_from_tool_input(tool_input)
        can_aggregate = _is_file_edit_tool(tool_name) and target_path is not None

        if can_aggregate:
            key = f"{tool_name}:{target_path}"
            existing = self.aggregated_edit_by_key.get(key)
            if existing:
                existing.total += 1
                existing.last_output = _summarize_tool_input(tool_name, tool_input)
                entry_id = existing.entry_id
                _update_tool_entry(
                    self.state,
                    entry_id,
                    "error" if existing.errors > 0 else "running",
                    f"Aggregated {tool_name} for {target_path}\nCompleted: {existing.completed}/{existing.total}",
                )
            else:
                entry_id = _push_transcript_entry(
                    self.state,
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
                self.aggregated_edit_by_key[key] = progress
                self.aggregated_edit_by_entry_id[entry_id] = progress
        else:
            entry_id = _push_transcript_entry(
                self.state,
                kind="tool",
                toolName=tool_name,
                status="running",
                body=_summarize_tool_input(tool_name, tool_input),
            )

        self.pending_tool_entries[tool_name].append(entry_id)
        _reset_scroll_if_needed(self.state)
        self.rerender()

    def on_tool_result(self, tool_name: str, output: str, is_error: bool) -> None:
        pending = self.pending_tool_entries.get(tool_name, [])
        entry_id = pending.pop(0) if pending else None
        if entry_id is not None:
            aggregated = self.aggregated_edit_by_entry_id.get(entry_id)
            if aggregated and aggregated.tool_name == tool_name:
                aggregated.completed += 1
                if is_error:
                    aggregated.errors += 1
                aggregated.last_output = output
                done = aggregated.completed >= aggregated.total
                if done:
                    self.state.recent_tools.append(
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
                status: Literal["running", "success", "error"] = (
                    "error" if aggregated.errors > 0 else ("success" if done else "running")
                )
                if done:
                    _finish_tool_entry(self.state, entry_id, status, body)
                    self.aggregated_edit_by_entry_id.pop(entry_id, None)
                    self.aggregated_edit_by_key.pop(f"{tool_name}:{aggregated.path}", None)
                else:
                    _update_tool_entry(self.state, entry_id, status, body)
            else:
                self.state.recent_tools.append(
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

                _finish_tool_entry(self.state, entry_id, "error" if is_error else "success", display_output)

        self.state.active_tool = None
        remaining = sum(len(v) for v in self.pending_tool_entries.values())
        self.state.active_tool_count = remaining
        if remaining > 0:
            self.state.status = f"{remaining} tool(s) still running..."
        else:
            self.state.status = None
        _reset_scroll_if_needed(self.state)
        self.rerender()

    def on_input_queue(self, update: dict) -> None:
        self.state.pending_inputs = update["pending"]
        for item in update["delivered"]:
            _push_transcript_entry(self.state, kind="user", body=item.get("display_content") or item["content"])
        self.state.returned_inputs.extend(item.get("display_content") or item["content"] for item in update["returned"])
        self.rerender()

    def on_usage(self, usage: dict) -> None:
        self.state.latest_usage = usage
        self.rerender()

    def on_tool_event(self, event: str, data: dict) -> None:
        if data.get("trace_id") and event in {"tool/call", "tool/result"}:
            self.rerender()


def _start_agent_turn(
    args: TtyAppArgs,
    state: ScreenState,
    rerender: Callable[[], None],
    input_text: str,
    prompt_message: ChatMessage | None,
) -> None:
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
    transcript = _TurnTranscript(state, rerender)

    # Migrate old sessions once; subsequent turns keep the stable prompt.
    if not args.messages or args.messages[0].get("_prompt_format") != PROMPT_FORMAT_VERSION:
        system: ChatMessage = {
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
    record_messages(state.session, args.messages)
    state.latest_usage = None

    args.permissions.begin_turn()
    if state.session is not None:
        state.input_queue.bind_session(state.session)
    state.input_queue.start(transcript.on_input_queue)

    _launch_agent_thread(args, state, rerender, transcript)


def _launch_agent_thread(
    args: TtyAppArgs, state: ScreenState, rerender: Callable[[], None], transcript: _TurnTranscript
) -> None:
    # Run agent turn in background thread to keep UI responsive
    from pepsicode.tui import app

    agent_result: dict = {"messages": None}
    agent_thread_lock = threading.Lock()

    def _run_agent_background():
        nonlocal agent_result
        try:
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
                    on_token=transcript.on_token,
                    on_tool_start=transcript.on_tool_start,
                    on_tool_result=transcript.on_tool_result,
                    on_tool_event=transcript.on_tool_event,
                    on_assistant_message=transcript.on_assistant_message,
                    on_error_message=transcript.on_error_message,
                    on_progress_message=transcript.on_progress_message,
                    context_manager=args.context_manager,
                    cost_tracker=state.cost_tracker,
                    on_usage=transcript.on_usage,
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
                except (OSError, ValueError, TypeError) as error:
                    logging.getLogger("pepsicode.tui.app").debug(
                        "Context state checkpoint failed (%s)", type(error).__name__
                    )
            with agent_thread_lock:
                agent_result["done"] = True
            state.is_busy = False
            state.active_tool = None
            state.active_tool_count = 0
            state._spinner_last_tick_at = 0.0
            state.status = None
            # Clear streaming state
            state.streaming_entry_id = None
            transcript.finish_thinking()
            _drain_tty_hook_notifications(args, state)
            state.streaming_text = ""
            rerender()

    agent_thread = threading.Thread(target=_run_agent_background, daemon=True)
    agent_thread.start()
    state.agent_thread = agent_thread
    # Assign lock BEFORE result -- the main loop checks agent_result first,
    # so the lock must already be available to avoid AttributeError.
    state.agent_lock = agent_thread_lock
    state.agent_result = agent_result
