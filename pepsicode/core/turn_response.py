"""Interpret assistant responses and settle finished model turns."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.stream_accumulator import _FetchedStep
from pepsicode.core.turn_context import _finish_hook_turn, append_queued_inputs
from pepsicode.execution.runtime import current_scope
from pepsicode.hooks import HookEngine
from pepsicode.logging_config import get_logger
from pepsicode.permissions import PermissionManager
from pepsicode.types import AgentStep, ChatMessage

logger = get_logger("agent_loop")
NUDGE_CONTINUE = "Continue immediately from your <progress> update with concrete tool calls, code changes, or an explicit <final> answer only if the task is complete."
NUDGE_AFTER_EMPTY_RESPONSE = "Your last response was empty after recent tool results. Continue immediately by trying the next concrete step, adapting to any tool errors, or giving an explicit <final> answer only if the task is complete."
NUDGE_AFTER_EMPTY_NO_TOOLS = "Your last response was empty. Continue immediately with concrete tool calls, code changes, or an explicit <final> answer only if the task is complete."
RESUME_AFTER_PAUSE = "Resume from the previous pause and continue immediately with the next concrete tool call, code change, or an explicit <final> answer only if the task is complete."
RESUME_AFTER_MAX_TOKENS = "Your previous response hit max_tokens during thinking before producing the next actionable step. Resume immediately and continue with the next concrete tool call, code change, or an explicit <final> answer only if the task is complete."


def _is_empty_assistant_response(content: str) -> bool:
    return not content.strip()


def _format_diagnostics(
    stop_reason: str | None, block_types: list[str] | None, ignored_block_types: list[str] | None
) -> str:
    parts = [
        *(["stop_reason=" + stop_reason] if stop_reason else []),
        *(["blocks=" + ",".join(block_types)] if block_types else []),
        *(["ignored=" + ",".join(ignored_block_types)] if ignored_block_types else []),
    ]
    return f" Diagnostics: {'; '.join(parts)}." if parts else ""


def _is_recoverable_thinking_stop(
    *, is_empty: bool, stop_reason: str | None, block_types: list[str] | None, ignored_block_types: list[str] | None
) -> bool:
    return (
        is_empty
        and stop_reason in {"pause_turn", "max_tokens"}
        and ("thinking" in (block_types or []) or "thinking" in (ignored_block_types or []))
    )


def _unfinished_step(
    reason: str | None,
    text: str,
    messages: list[ChatMessage],
    hooks: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    callback: Callable[[str], None] | None = None,
    *,
    max_tokens: int | None = None,
    max_tokens_source: str | None = None,
) -> list[ChatMessage] | None:
    if reason not in {"max_tokens", "stream_incomplete", "pause_turn", "refusal"}:
        return None
    msg = f"Model step stopped with {reason}; the task is incomplete and no tools from this response were dispatched."
    if reason == "max_tokens" and type(max_tokens) is int and max_tokens > 0:
        src = f", source={max_tokens_source}" if max_tokens_source else ""
        hint = (
            "; set maxOutputTokens or PEPSI_CODE_MAX_OUTPUT_TOKENS to adjust"
            if max_tokens_source in {"fallback", "probed"}
            else ""
        )
        msg += f" (max_tokens={max_tokens}{src}{hint})"
    if text:
        messages.append({"role": "assistant_progress", "content": text})
    messages.append({"role": "assistant", "content": msg, "isError": True, "finishReason": reason})
    if callback:
        callback(msg)
    return _finish_hook_turn(
        messages, hooks, cwd=cwd, permissions=permissions, agent_scope=agent_scope, status="error", error=msg
    )


def _model_error_message(error: Exception) -> str:
    if isinstance(error, ConnectionError):
        return f"Network error (connection failed or dropped): {error}"
    if isinstance(error, TimeoutError):
        return f"Model API timeout: {error}"
    return f"Model API error ({type(error).__name__}): {error}"


def _finish_model_error(
    messages: list[ChatMessage],
    hooks: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    message: str,
    notify: Callable[[str], None] | None,
) -> list[ChatMessage]:
    logger.error("%s", message)
    if notify:
        notify(message)
    messages.append({"role": "assistant", "content": message, "isError": True})
    return _finish_hook_turn(
        messages, hooks, cwd=cwd, permissions=permissions, agent_scope=agent_scope, status="error", error=message
    )


def _finish_cancelled_turn(
    messages: list[ChatMessage],
    hooks: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    scope: str,
    notify: Callable[[str], None] | None,
) -> list[ChatMessage]:
    msg = "Task stopped by user."
    messages.append({"role": "assistant", "content": msg})
    if notify:
        notify(msg)
    ex = current_scope()
    timed_out = ex is not None and ex.deadline is not None and time.monotonic() >= ex.deadline
    return _finish_hook_turn(
        messages,
        hooks,
        cwd=cwd,
        permissions=permissions,
        agent_scope=scope,
        status="timed_out" if timed_out else "cancelled",
    )


@dataclass(slots=True)
class _TurnLoopState:
    saw_tool_result: bool = False
    empty_response_retry_count: int = 0
    recoverable_thinking_retry_count: int = 0
    overflow_retry_count: int = 0
    tool_error_count: int = 0
    step: int = 0


def _append_thinking_blocks(current_messages: list[ChatMessage], step: AgentStep) -> None:
    if blocks := getattr(step, "thinkingBlocks", None):
        entry: ChatMessage = {"role": "assistant_thinking", "blocks": blocks}
        if meta := getattr(step, "thinkingMeta", None):
            if any(isinstance(item, dict) and item for item in meta):
                entry["thinkingMeta"] = meta
        current_messages.append(entry)


def _handle_assistant_step(
    fetched: _FetchedStep,
    current_messages: list[ChatMessage],
    state: _TurnLoopState,
    *,
    hook_engine: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    on_assistant_message: Callable[[str], None] | None,
    on_progress_message: Callable[[str], None] | None,
    error_notify: Callable[[str], None] | None,
    yield_after_progress: Callable[[], bool] | None,
    input_queue: TurnInputQueue | None,
    cancellation_event: Any | None,
) -> list[ChatMessage] | None:
    next_step, diag = fetched.step, fetched.step.diagnostics
    is_empty = _is_empty_assistant_response(next_step.content)
    hook_kw = dict(cwd=cwd, permissions=permissions, agent_scope=agent_scope)
    if not is_empty and getattr(next_step, "kind", None) == "progress":
        _append_thinking_blocks(current_messages, next_step)
        if on_progress_message:
            on_progress_message(next_step.content)
        current_messages.append({"role": "assistant_progress", "content": next_step.content})
        if yield_after_progress is not None and yield_after_progress():
            return _finish_hook_turn(current_messages, hook_engine, **hook_kw)
        current_messages.append({"role": "user", "internal": True, "content": NUDGE_CONTINUE})
        return None
    stop_reason = diag.stopReason if diag else None
    if state.recoverable_thinking_retry_count < 3 and _is_recoverable_thinking_stop(
        is_empty=is_empty,
        stop_reason=stop_reason,
        block_types=diag.blockTypes if diag else None,
        ignored_block_types=diag.ignoredBlockTypes if diag else None,
    ):
        state.recoverable_thinking_retry_count += 1
        _append_thinking_blocks(current_messages, next_step)
        prog = (
            "Model hit max_tokens during thinking; requesting the next step."
            if stop_reason == "max_tokens"
            else "Model returned pause_turn; requesting the next step."
        )
        if on_progress_message:
            on_progress_message(prog)
        current_messages.extend(
            [
                {"role": "assistant_progress", "content": prog},
                {
                    "role": "user",
                    "internal": True,
                    "content": RESUME_AFTER_PAUSE if stop_reason == "pause_turn" else RESUME_AFTER_MAX_TOKENS,
                },
            ]
        )
        return None
    if is_empty and state.empty_response_retry_count < 2:
        state.empty_response_retry_count += 1
        current_messages.append(
            {
                "role": "user",
                "internal": True,
                "content": NUDGE_AFTER_EMPTY_RESPONSE if state.saw_tool_result else NUDGE_AFTER_EMPTY_NO_TOOLS,
            }
        )
        return None
    if is_empty:
        suffix = _format_diagnostics(
            stop_reason, diag.blockTypes if diag else None, diag.ignoredBlockTypes if diag else None
        )
        if state.saw_tool_result:
            fallback = (
                f"Model returned an empty response after tool execution and the turn was stopped. There were {state.tool_error_count} tool error(s); retry, adjust the command, or choose a different approach.{suffix}"
                if state.tool_error_count > 0
                else f"Model returned an empty response after tool execution and the turn was stopped. Retry or ask the model to continue the remaining steps.{suffix}"
            )
        else:
            fallback = f"Model returned an empty response and the turn was stopped.{suffix}"
        if error_notify:
            error_notify(fallback)
        _append_thinking_blocks(current_messages, next_step)
        current_messages.append({"role": "assistant", "content": fallback})
        return _finish_hook_turn(current_messages, hook_engine, status="error", error=fallback, **hook_kw)

    _append_thinking_blocks(current_messages, next_step)
    if on_assistant_message:
        on_assistant_message(next_step.content)
    current_messages.append({"role": "assistant", "content": next_step.content})
    if input_queue is not None and not (cancellation_event is not None and cancellation_event.is_set()):
        if append_queued_inputs(current_messages, input_queue.take_steering(), hook_engine=hook_engine, **hook_kw):
            return None
    return _finish_hook_turn(current_messages, hook_engine, **hook_kw)
