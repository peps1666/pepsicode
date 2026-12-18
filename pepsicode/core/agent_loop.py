from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, cast

from pepsicode.cancellation import TurnCancelledError, cancellable_turn, raise_if_cancelled
from pepsicode.context.context_artifacts import ContextArtifactStore
from pepsicode.context.context_manager import ContextManager
from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.session_tree import checkpoint_messages
from pepsicode.core.stream_accumulator import _accumulate_stream_tokens, _fetch_stream_step, _FetchedStep, _StepFetcher
from pepsicode.core.tool_batch import (
    MAX_PARALLEL_TOOLS as MAX_PARALLEL_TOOLS,
)
from pepsicode.core.tool_batch import (
    _execute_calls_in_order,
    _execute_tool_step,
)
from pepsicode.core.tool_batch import (
    _is_concurrency_safe as _is_concurrency_safe,
)
from pepsicode.core.tool_batch import (
    _tool_recovery_nudge as _tool_recovery_nudge,
)
from pepsicode.core.turn_context import (
    _check_budget,
    _compact_overflow,
    _emit_hook,
    _finish_hook_turn,
    _messages_for_model,
    _notify_usage,
    _prepare_turn_context,
    _record_cost_usage,
    _worker_rounds_left,
    append_queued_inputs,
)
from pepsicode.core.turn_context import _hook_metadata as _hook_metadata
from pepsicode.core.turn_response import (
    NUDGE_AFTER_EMPTY_NO_TOOLS as NUDGE_AFTER_EMPTY_NO_TOOLS,
)
from pepsicode.core.turn_response import (
    NUDGE_AFTER_EMPTY_RESPONSE as NUDGE_AFTER_EMPTY_RESPONSE,
)
from pepsicode.core.turn_response import (
    NUDGE_CONTINUE,
    _append_thinking_blocks,
    _finish_cancelled_turn,
    _finish_model_error,
    _handle_assistant_step,
    _is_recoverable_thinking_stop,
    _model_error_message,
    _TurnLoopState,
    _unfinished_step,
)
from pepsicode.core.turn_response import RESUME_AFTER_MAX_TOKENS as RESUME_AFTER_MAX_TOKENS
from pepsicode.core.turn_response import RESUME_AFTER_PAUSE as RESUME_AFTER_PAUSE
from pepsicode.core.turn_response import _format_diagnostics as _format_diagnostics
from pepsicode.core.turn_response import _is_empty_assistant_response as _is_empty_assistant_response
from pepsicode.execution.runtime import ModelRequestLimitError, current_scope, scoped_turn
from pepsicode.hooks import HookEngine, HookEvent
from pepsicode.llm.anthropic_adapter import ContextOverflowError
from pepsicode.llm.cost_tracker import BudgetExceededError, CostTracker
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.types import ChatMessage, ModelAdapter, StreamToken
from pepsicode.usage import prompt_tokens


def _run_turn_core(
    *,
    model: ModelAdapter,
    tools: ToolRegistry,
    messages: list[ChatMessage],
    cwd: str,
    fetch_step: _StepFetcher,
    permissions: PermissionManager | None = None,
    max_steps: int | None = 50,
    on_tool_start: Callable[[str, dict], None] | None = None,
    on_tool_result: Callable[[str, str, bool], None] | None = None,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    on_assistant_message: Callable[[str], None] | None = None,
    on_progress_message: Callable[[str], None] | None = None,
    error_notify: Callable[[str], None] | None = None,
    cancel_notify: Callable[[str], None] | None = None,
    yield_after_progress: Callable[[], bool] | None = None,
    context_manager: ContextManager | None = None,
    cost_tracker: CostTracker | None = None,
    cost_limit_usd: float | None = None,
    on_usage: Callable[[dict], None] | None = None,
    hook_engine: HookEngine | None = None,
    agent_scope: str = "main",
    memory: Any | None = None,
    cancellation_event: Any | None = None,
    input_queue: TurnInputQueue | None = None,
) -> list[ChatMessage]:
    current_messages = list(messages)
    checkpoint_messages(current_messages)
    state, artifact_store = _TurnLoopState(), ContextArtifactStore.for_workspace(cwd)
    hook_ctx = dict(cwd=cwd, permissions=permissions, agent_scope=agent_scope)
    _emit_hook(
        hook_engine,
        HookEvent.SUBAGENT_START if agent_scope.startswith("subagent") else HookEvent.AGENT_START,
        data={"message_count": len(current_messages)},
        **hook_ctx,
    )
    if context_manager:
        current_messages = _prepare_turn_context(
            current_messages,
            context_manager,
            hook_engine=hook_engine,
            on_assistant_message=on_assistant_message,
            **hook_ctx,
        )

    while max_steps is None or state.step < max_steps:
        if (scope := current_scope()) is not None and scope.parent_task_id:
            scope.check_cancelled()
        state.step += 1
        checkpoint_messages(current_messages)
        _check_budget(cost_tracker, cost_limit_usd)
        if input_queue is not None and not (cancellation_event is not None and cancellation_event.is_set()):
            append_queued_inputs(current_messages, input_queue.take_steering(), hook_engine=hook_engine, **hook_ctx)
        if context_manager is not None:
            context_manager.messages = cast(list[dict[str, Any]], current_messages)
            if context_manager.should_auto_compact():
                before = len(current_messages)
                current_messages = cast(list[ChatMessage], context_manager.compact_messages())
                if context_manager.last_compaction_changed:
                    _emit_hook(
                        hook_engine,
                        HookEvent.CONTEXT_COMPACT,
                        data={"reason": "automatic", "before": before, "after": len(current_messages)},
                        **hook_ctx,
                    )
        try:
            raise_if_cancelled()
            prepared = _messages_for_model(
                current_messages,
                hook_engine,
                cwd=cwd,
                permissions=permissions,
                tools=tools,
                memory=memory,
                runtime=getattr(model, "runtime", None),
                worker_rounds_left=_worker_rounds_left(agent_scope, max_steps, state.step),
            )
            active_scope = current_scope()
            with active_scope.observe_activity("model", "model-turn") if active_scope is not None else nullcontext():
                fetched = fetch_step(prepared, current_messages)
            raise_if_cancelled()
        except TurnCancelledError:
            return _finish_cancelled_turn(current_messages, hook_engine, cwd, permissions, agent_scope, cancel_notify)
        except (KeyboardInterrupt, BudgetExceededError, ModelRequestLimitError):
            raise
        except ContextOverflowError as error:
            current_messages, fallback = _compact_overflow(
                current_messages,
                error,
                state,
                context_manager=context_manager,
                hook_engine=hook_engine,
                on_progress_message=on_progress_message,
                **hook_ctx,
            )
            if fallback is None:
                continue
            return _finish_model_error(
                current_messages, hook_engine, cwd, permissions, agent_scope, fallback, error_notify
            )
        except Exception as error:
            return _finish_model_error(
                current_messages, hook_engine, cwd, permissions, agent_scope, _model_error_message(error), error_notify
            )

        if context_manager is not None and isinstance(usage := getattr(model, "last_usage", None), dict):
            context_manager.update_usage(prompt_tokens(usage), usage.get("output_tokens", 0))
        _record_cost_usage(model, cost_tracker)
        _notify_usage(model, on_usage)

        next_step = fetched.step
        diag = next_step.diagnostics
        stop_reason = diag.stopReason if diag else None
        recoverable = state.recoverable_thinking_retry_count < 3 and _is_recoverable_thinking_stop(
            is_empty=not next_step.content.strip() and not next_step.calls,
            stop_reason=stop_reason,
            block_types=diag.blockTypes if diag else None,
            ignored_block_types=diag.ignoredBlockTypes if diag else None,
        )
        if (
            not recoverable
            and (
                unfinished := _unfinished_step(
                    stop_reason,
                    fetched.raw_content,
                    current_messages,
                    hook_engine,
                    cwd,
                    permissions,
                    agent_scope,
                    error_notify,
                    max_tokens=getattr(model, "last_request_max_tokens", None),
                    max_tokens_source=getattr(model, "last_request_max_tokens_source", None),
                )
            )
            is not None
        ):
            return unfinished

        if next_step.type == "assistant":
            if (
                finished := _handle_assistant_step(
                    fetched,
                    current_messages,
                    state,
                    hook_engine=hook_engine,
                    on_assistant_message=on_assistant_message,
                    on_progress_message=on_progress_message,
                    error_notify=error_notify,
                    yield_after_progress=yield_after_progress,
                    input_queue=input_queue,
                    cancellation_event=cancellation_event,
                    **hook_ctx,
                )
            ) is not None:
                return finished
            continue

        _append_thinking_blocks(current_messages, next_step)
        if next_step.content:
            if next_step.contentKind == "progress":
                if on_progress_message:
                    on_progress_message(next_step.content)
                current_messages.append({"role": "assistant_progress", "content": next_step.content})
                if not next_step.calls:
                    current_messages.append({"role": "user", "internal": True, "content": NUDGE_CONTINUE})
            else:
                if on_assistant_message:
                    on_assistant_message(next_step.content)
                current_messages.append({"role": "assistant", "content": next_step.content})
        if not next_step.calls and next_step.content and next_step.contentKind != "progress":
            if input_queue is not None and not (cancellation_event is not None and cancellation_event.is_set()):
                if append_queued_inputs(
                    current_messages, input_queue.take_steering(), hook_engine=hook_engine, **hook_ctx
                ):
                    continue
            return _finish_hook_turn(current_messages, hook_engine, **hook_ctx)

        if (
            await_res := _execute_tool_step(
                next_step,
                current_messages,
                state,
                tools=tools,
                hook_engine=hook_engine,
                memory=memory,
                cancellation_event=cancellation_event,
                context_manager=context_manager,
                artifact_store=artifact_store,
                on_tool_start=on_tool_start,
                on_tool_result=on_tool_result,
                on_tool_event=on_tool_event,
                execute_calls=_execute_calls_in_order,
                **hook_ctx,
            )
        ) is not None:
            if on_assistant_message:
                on_assistant_message(await_res.output)
            current_messages.append({"role": "assistant", "content": await_res.output, "awaitingUser": True})
            return _finish_hook_turn(current_messages, hook_engine, status="awaiting_user", **hook_ctx)

    fallback = "Reached the maximum tool step limit for this turn."
    if error_notify:
        error_notify(fallback)
    current_messages.append({"role": "assistant", "content": fallback})
    return _finish_hook_turn(current_messages, hook_engine, status="max_steps", error=fallback, **hook_ctx)


@scoped_turn
@cancellable_turn
def run_agent_turn(*, model: ModelAdapter, **kwargs: Any) -> list[ChatMessage]:
    def fetch_sync(prepared: list[ChatMessage], _current: list[ChatMessage]) -> _FetchedStep:
        step = model.next(prepared)
        return _FetchedStep(step=step, raw_content=step.content, stream_mode=False)

    notify = kwargs.get("on_assistant_message")
    return _run_turn_core(model=model, fetch_step=fetch_sync, error_notify=notify, cancel_notify=notify, **kwargs)


@scoped_turn
@cancellable_turn
def run_agent_turn_stream(
    *,
    model: ModelAdapter,
    on_token: Callable[[StreamToken], None] | None = None,
    on_error_message: Callable[[str], None] | None = None,
    **kwargs: Any,
) -> list[ChatMessage]:
    def fetch_stream(prepared: list[ChatMessage], current: list[ChatMessage]) -> _FetchedStep:
        return _fetch_stream_step(
            prepared,
            current,
            model=model,
            on_token=on_token,
            on_tool_event=kwargs.get("on_tool_event"),
            on_progress_message=kwargs.get("on_progress_message"),
            context_manager=kwargs.get("context_manager"),
            accumulate=_accumulate_stream_tokens,
        )

    return _run_turn_core(
        model=model,
        fetch_step=fetch_stream,
        error_notify=on_error_message or kwargs.get("on_assistant_message"),
        cancel_notify=kwargs.get("on_progress_message"),
        **kwargs,
    )
