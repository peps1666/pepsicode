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
from pepsicode.types import (
    AgentStep,
    ChatMessage,
)

logger = get_logger("agent_loop")


# Constants: reusable nudge/prompt text
NUDGE_CONTINUE = (
    "Continue immediately from your <progress> update with concrete tool calls, "
    "code changes, or an explicit <final> answer only if the task is complete."
)

NUDGE_AFTER_EMPTY_RESPONSE = (
    "Your last response was empty after recent tool results. Continue immediately "
    "by trying the next concrete step, adapting to any tool errors, or giving an "
    "explicit <final> answer only if the task is complete."
)

NUDGE_AFTER_EMPTY_NO_TOOLS = (
    "Your last response was empty. Continue immediately with concrete tool calls, "
    "code changes, or an explicit <final> answer only if the task is complete."
)

RESUME_AFTER_PAUSE = (
    "Resume from the previous pause and continue immediately with the next concrete "
    "tool call, code change, or an explicit <final> answer only if the task is complete."
)

RESUME_AFTER_MAX_TOKENS = (
    "Your previous response hit max_tokens during thinking before producing the next "
    "actionable step. Resume immediately and continue with the next concrete tool call, "
    "code change, or an explicit <final> answer only if the task is complete."
)


def _is_empty_assistant_response(content: str) -> bool:
    return len(content.strip()) == 0


def _format_diagnostics(
    stop_reason: str | None, block_types: list[str] | None, ignored_block_types: list[str] | None
) -> str:
    parts: list[str] = []
    if stop_reason:
        parts.append(f"stop_reason={stop_reason}")
    if block_types:
        parts.append(f"blocks={','.join(block_types)}")
    if ignored_block_types:
        parts.append(f"ignored={','.join(ignored_block_types)}")
    return f" Diagnostics: {'; '.join(parts)}." if parts else ""


def _is_recoverable_thinking_stop(
    *, is_empty: bool, stop_reason: str | None, block_types: list[str] | None, ignored_block_types: list[str] | None
) -> bool:
    if not is_empty:
        return False
    if stop_reason not in {"pause_turn", "max_tokens"}:
        return False
    return "thinking" in (block_types or []) or "thinking" in (ignored_block_types or [])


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
    message = (
        f"Model step stopped with {reason}; the task is incomplete and no tools from this response were dispatched."
    )
    if reason == "max_tokens" and isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
        source_note = f", source={max_tokens_source}" if max_tokens_source else ""
        hint = (
            "; set maxOutputTokens or PEPSI_CODE_MAX_OUTPUT_TOKENS to adjust"
            if max_tokens_source in {"fallback", "probed"}
            else ""
        )
        message += f" (max_tokens={max_tokens}{source_note}{hint})"
    if text:
        messages.append({"role": "assistant_progress", "content": text})
    messages.append({"role": "assistant", "content": message, "isError": True, "finishReason": reason})
    if callback:
        callback(message)
    return _finish_hook_turn(
        messages, hooks, cwd=cwd, permissions=permissions, agent_scope=agent_scope, status="error", error=message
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
    message = "Task stopped by user."
    messages.append({"role": "assistant", "content": message})
    if notify:
        notify(message)
    execution = current_scope()
    timed_out = execution is not None and execution.deadline is not None and time.monotonic() >= execution.deadline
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
    thinking_blocks = getattr(step, "thinkingBlocks", None)
    if thinking_blocks:
        current_messages.append({"role": "assistant_thinking", "blocks": thinking_blocks})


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
    next_step = fetched.step
    diagnostics = next_step.diagnostics
    is_empty = _is_empty_assistant_response(next_step.content)
    if not is_empty and getattr(next_step, "kind", None) == "progress":
        _append_thinking_blocks(current_messages, next_step)
        if on_progress_message:
            on_progress_message(next_step.content)
        current_messages.append({"role": "assistant_progress", "content": next_step.content})
        if yield_after_progress is not None and yield_after_progress():
            return _finish_hook_turn(
                current_messages, hook_engine, cwd=cwd, permissions=permissions, agent_scope=agent_scope
            )
        current_messages.append(
            {
                "role": "user",
                "internal": True,
                "content": NUDGE_CONTINUE,
            }
        )
        return None

    if (
        _is_recoverable_thinking_stop(
            is_empty=is_empty,
            stop_reason=diagnostics.stopReason if diagnostics else None,
            block_types=diagnostics.blockTypes if diagnostics else None,
            ignored_block_types=diagnostics.ignoredBlockTypes if diagnostics else None,
        )
        and state.recoverable_thinking_retry_count < 3
    ):
        state.recoverable_thinking_retry_count += 1
        stop_reason = diagnostics.stopReason if diagnostics else None
        _append_thinking_blocks(current_messages, next_step)
        progress_content = (
            "Model hit max_tokens during thinking; requesting the next step."
            if stop_reason == "max_tokens"
            else "Model returned pause_turn; requesting the next step."
        )
        if on_progress_message:
            on_progress_message(progress_content)
        current_messages.append({"role": "assistant_progress", "content": progress_content})
        current_messages.append(
            {
                "role": "user",
                "internal": True,
                "content": (RESUME_AFTER_PAUSE if stop_reason == "pause_turn" else RESUME_AFTER_MAX_TOKENS),
            }
        )
        return None

    if is_empty and state.empty_response_retry_count < 2:
        state.empty_response_retry_count += 1
        current_messages.append(
            {
                "role": "user",
                "internal": True,
                "content": (NUDGE_AFTER_EMPTY_RESPONSE if state.saw_tool_result else NUDGE_AFTER_EMPTY_NO_TOOLS),
            }
        )
        return None

    if is_empty:
        diagnostics_suffix = _format_diagnostics(
            diagnostics.stopReason if diagnostics else None,
            diagnostics.blockTypes if diagnostics else None,
            diagnostics.ignoredBlockTypes if diagnostics else None,
        )
        if state.saw_tool_result:
            fallback = (
                f"Model returned an empty response after tool execution and the turn was stopped. There were {state.tool_error_count} tool error(s); retry, adjust the command, or choose a different approach.{diagnostics_suffix}"
                if state.tool_error_count > 0
                else f"Model returned an empty response after tool execution and the turn was stopped. Retry or ask the model to continue the remaining steps.{diagnostics_suffix}"
            )
        else:
            fallback = f"Model returned an empty response and the turn was stopped.{diagnostics_suffix}"
        if error_notify:
            error_notify(fallback)
        _append_thinking_blocks(current_messages, next_step)
        current_messages.append({"role": "assistant", "content": fallback})
        return _finish_hook_turn(
            current_messages,
            hook_engine,
            cwd=cwd,
            permissions=permissions,
            agent_scope=agent_scope,
            status="error",
            error=fallback,
        )

    _append_thinking_blocks(current_messages, next_step)
    if on_assistant_message:
        on_assistant_message(next_step.content)
    current_messages.append({"role": "assistant", "content": next_step.content})
    if input_queue is not None and not (cancellation_event is not None and cancellation_event.is_set()):
        if append_queued_inputs(
            current_messages,
            input_queue.take_steering(),
            cwd=cwd,
            permissions=permissions,
            hook_engine=hook_engine,
            agent_scope=agent_scope,
        ):
            return None
    return _finish_hook_turn(
        current_messages,
        hook_engine,
        cwd=cwd,
        permissions=permissions,
        agent_scope=agent_scope,
    )
