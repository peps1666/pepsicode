"""Prepare turn messages, admit steering, and emit lifecycle hooks."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from pepsicode.context.context_manager import ContextManager
from pepsicode.core.input_queue import QueuedInput
from pepsicode.core.session_tree import checkpoint_messages
from pepsicode.execution.runtime import current_scope
from pepsicode.hooks import HookContext, HookEngine, HookEvent
from pepsicode.llm.anthropic_adapter import ContextOverflowError
from pepsicode.llm.cost_tracker import BudgetExceededError, CostTracker
from pepsicode.logging_config import get_logger
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.types import ChatMessage, ModelAdapter

if TYPE_CHECKING:
    from pepsicode.core.turn_response import _TurnLoopState

logger = get_logger("agent_loop")


def _record_cost_usage(model: ModelAdapter, cost_tracker: CostTracker | None) -> None:
    if cost_tracker is None:
        return
    if getattr(model, "_usage_recorded", False):
        cast(Any, model)._usage_recorded = False
        return
    if not isinstance(usage := getattr(model, "last_usage", None), dict):
        return
    runtime = getattr(model, "runtime", None) or {}
    model_name = usage.get("model") or runtime.get("model") or getattr(model, "name", None) or "default"
    cost_tracker.add_usage(
        model=model_name,
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=usage.get("output_tokens", 0),
        cache_read_tokens=usage.get("cache_read_tokens", 0),
        cache_write_tokens=usage.get("cache_write_tokens", 0),
    )


def _notify_usage(model: ModelAdapter, on_usage: Callable[[dict], None] | None) -> None:
    if on_usage is not None and isinstance(usage := getattr(model, "last_usage", None), dict):
        try:
            on_usage(dict(usage))
        except Exception as error:  # noqa: BLE001
            logger.debug("Usage callback failed: %s", error)


def _check_budget(cost_tracker: CostTracker | None, cost_limit_usd: float | None) -> None:
    if cost_tracker is not None and cost_limit_usd is not None and cost_tracker.total_cost_usd >= cost_limit_usd:
        raise BudgetExceededError(limit=cost_limit_usd, spent=cost_tracker.total_cost_usd)


def _hook_metadata(permissions: PermissionManager | None, agent_scope: str, **extra: Any) -> dict[str, Any]:
    mode = getattr(permissions, "mode", "default")
    return {"permission_mode": getattr(mode, "value", str(mode)), "agent_scope": agent_scope, **extra}


def _emit_hook(
    hook_engine: HookEngine | None,
    event: HookEvent,
    *,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    data: dict[str, Any] | None = None,
) -> None:
    if hook_engine is None:
        return
    try:
        hook_engine.emit(
            event, HookContext(event=event, cwd=cwd, data=data or {}, metadata=_hook_metadata(permissions, agent_scope))
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Hook event %s failed: %s", event.value, error)


def _worker_rounds_left(agent_scope: str, max_steps: int | None, step: int) -> int | None:
    if not agent_scope.startswith("subagent") or max_steps is None:
        return None
    remaining = max_steps - step + 1
    if (scope := current_scope()) and scope.request_limit is not None:
        remaining = min(remaining, scope.request_limit - scope.requests)
    return max(0, remaining)


def _append_projection(
    messages: list[ChatMessage], kind: str, text: str, *, active: bool = True, refresh_on_human: bool = False
) -> None:
    prior_idx, prior = next(
        (
            (i, m)
            for i in range(len(messages) - 1, -1, -1)
            if isinstance((m := messages[i]).get("source"), dict) and m["source"].get("kind") == kind
        ),
        (-1, None),
    )
    new_human = refresh_on_human and any(
        m.get("role") == "user" and not m.get("internal") for m in messages[prior_idx + 1 :]
    )
    if (active or prior) and (prior is None or prior.get("content") != text or new_human):
        messages.append(
            cast(ChatMessage, {"role": "user", "internal": True, "content": text, "source": {"kind": kind}})
        )


def _messages_for_model(
    messages: list[ChatMessage],
    hook_engine: HookEngine | None,
    *,
    cwd: str | None = None,
    permissions: PermissionManager | None = None,
    tools: ToolRegistry | None = None,
    memory: Any | None = None,
    runtime: dict | None = None,
    worker_rounds_left: int | None = None,
) -> list[ChatMessage]:
    from pepsicode.agents.notices import deliver_agent_notices
    from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
    from pepsicode.core.task_control import task_context

    deliver_agent_notices(messages)
    if cwd is not None:
        from pepsicode.context.instructions import load_agent_instructions

        instructions = load_agent_instructions(cwd)
        body = instructions or "No AGENTS.md instructions apply. Previously loaded file instructions no longer apply."
        _append_projection(
            messages,
            "agent-instructions-projection",
            f'<system-reminder kind="agent-instructions">\nThe latest agent-instructions reminder replaces all earlier agent-instructions reminders.\n{body}\n</system-reminder>',
            active=bool(instructions),
        )
    if (
        messages
        and messages[0].get("_prompt_format") == PROMPT_FORMAT_VERSION
        and cwd is not None
        and tools is not None
    ):
        sections: list[str] = []
        build_session_prompt(
            cwd,
            permissions.get_summary() if permissions else [],
            skills=tools.get_skills(),
            mcp_servers=tools.get_mcp_servers(),
            memory_manager=memory,
            governance=bool((runtime or {}).get("governance")),
            plan_mode=permissions.is_plan_mode if permissions else False,
            plan_file_path=permissions.plan_file_path if permissions else None,
            dynamic_sections=sections,
        )
        _append_projection(
            messages,
            "session-context-projection",
            '<system-reminder kind="session-context">\nThe latest session-context reminder replaces all earlier session-context reminders.\n'
            + "\n\n".join(sections)
            + "\n</system-reminder>",
            refresh_on_human=True,
        )
    contract = task_context()
    content = contract["content"] if contract else "No task contract is currently active."
    _append_projection(
        messages,
        "task-policy-projection",
        f'<system-reminder kind="task-contract">\nHost task state follows; the latest task-contract reminder supersedes earlier ones.\n{content}\n</system-reminder>',
        active=bool(contract),
        refresh_on_human=True,
    )
    if hook_engine is not None and (hook_ctx := hook_engine.drain_context_messages()):
        messages.append(
            cast(
                ChatMessage,
                {
                    "role": "user",
                    "internal": True,
                    "content": '<system-reminder kind="hook-context">\n'
                    + "\n\n".join(hook_ctx)
                    + "\n</system-reminder>",
                    "source": {"kind": "hook-context"},
                },
            )
        )
    checkpoint_messages(messages)
    if worker_rounds_left is not None:
        guidance = (
            "This is your final available model round. Return an explicit <final> summary now, including findings, evidence and any unfinished work. Do not start more exploration or tool calls."
            if worker_rounds_left <= 1
            else "Reserve the last round for a final summary. Use only essential tools now."
            if worker_rounds_left == 2
            else "Keep the investigation focused and reserve a round to finish."
        )
        return [
            *messages,
            cast(
                ChatMessage,
                {
                    "role": "user",
                    "internal": True,
                    "content": (
                        f'<system-reminder kind="worker-round-budget">\nRemaining model rounds including this request: {worker_rounds_left}. '
                        "This counts model rounds, not individual tool calls. Reports also require tool calls. "
                        f"A ready report saves a result but does not end the turn. {guidance} Never claim unfinished work is complete.\n</system-reminder>"
                    ),
                },
            ),
        ]
    return messages


def _finish_hook_turn(
    messages: list[ChatMessage],
    hook_engine: HookEngine | None,
    *,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    status: str = "completed",
    error: str = "",
) -> list[ChatMessage]:
    if agent_scope.startswith("subagent") and messages and messages[-1].get("role") == "assistant":
        messages[-1]["turnStatus"] = status
    if status in {"error", "max_steps"} and messages and messages[-1].get("role") == "assistant":
        messages[-1]["isError"] = True
        if error.startswith(("Network error", "Model API timeout")):
            messages[-1]["finishReason"] = "model_transport_failure"
    checkpoint_messages(messages)
    kw = dict(cwd=cwd, permissions=permissions, agent_scope=agent_scope)
    if error:
        _emit_hook(hook_engine, HookEvent.ERROR, data={"error": error, "status": status}, **kw)
    if asst := next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "assistant"), ""):
        _emit_hook(hook_engine, HookEvent.ASSISTANT_OUTPUT, data={"assistant_output": asst, "status": status}, **kw)
    _emit_hook(
        hook_engine,
        HookEvent.SUBAGENT_STOP if agent_scope.startswith("subagent") else HookEvent.AGENT_STOP,
        data={"status": status, "error": error, "message_count": len(messages)},
        **kw,
    )
    return messages


def append_queued_inputs(
    messages, pending: list[QueuedInput], *, cwd, permissions=None, hook_engine=None, agent_scope="main"
) -> bool:
    if not pending:
        return False
    import copy

    from pepsicode.core.task_control import admit_steering

    before = copy.deepcopy(messages)
    messages.extend(item.message() for item in pending)
    try:
        admit_steering(pending, messages=messages)
    except BaseException:
        messages[:] = before
        raise
    for item in pending:
        if not item.external:
            _emit_hook(
                hook_engine,
                HookEvent.USER_INPUT,
                cwd=cwd,
                permissions=permissions,
                agent_scope=agent_scope,
                data={
                    "user_input": item.display_content or item.content,
                    "expanded_input": item.content,
                    "input_mode": item.mode,
                },
            )
    if (queue := getattr(current_scope(), "input_queue", None)) is not None:
        queue.acknowledge(pending)
    return True


def _compact_overflow(
    current_messages: list[ChatMessage],
    error: ContextOverflowError,
    state: _TurnLoopState,
    *,
    context_manager: ContextManager | None,
    hook_engine: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    on_progress_message: Callable[[str], None] | None,
) -> tuple[list[ChatMessage], str | None]:
    if context_manager is None or state.overflow_retry_count >= 3:
        return current_messages, f"Context too large and could not be compacted further: {error}"
    state.overflow_retry_count += 1
    logger.warning("Context overflow (%s); compacting and retrying (attempt %d)", error, state.overflow_retry_count)
    context_manager.messages, prev = cast(list[dict[str, Any]], current_messages), len(current_messages)
    current_messages = cast(list[ChatMessage], context_manager.compact_messages(force=True))
    _emit_hook(
        hook_engine,
        HookEvent.CONTEXT_COMPACT,
        cwd=cwd,
        permissions=permissions,
        agent_scope=agent_scope,
        data={"reason": "overflow", "before": prev, "after": len(current_messages)},
    )
    if not context_manager.last_compaction_changed:
        if state.overflow_retry_count > 1:
            return (
                current_messages,
                f"Context too large and safe compaction made no progress ({context_manager.last_compaction_error or 'no safe reduction was available'}): {error}",
            )
        logger.warning("Compaction made no change; allowing one direct retry before circuit break")
    elif on_progress_message:
        on_progress_message(context_manager.get_context_summary())
    state.step -= 1
    return current_messages, None


def _prepare_turn_context(
    current_messages: list[ChatMessage],
    context_manager: ContextManager,
    *,
    hook_engine: HookEngine | None,
    cwd: str,
    permissions: PermissionManager | None,
    agent_scope: str,
    on_assistant_message: Callable[[str], None] | None,
) -> list[ChatMessage]:
    context_manager.update_runtime_state(cwd, permissions)
    context_manager.messages = cast(list[dict[str, Any]], current_messages)
    s = context_manager.get_stats()
    logger.info("Context: %d tokens (%.0f%%), %d messages", s.total_tokens, s.usage_percentage, s.messages_count)
    if context_manager.should_auto_compact():
        logger.warning("Context near limit, auto-compacting...")
        prev = len(current_messages)
        current_messages = cast(list[ChatMessage], context_manager.compact_messages())
        _emit_hook(
            hook_engine,
            HookEvent.CONTEXT_COMPACT,
            cwd=cwd,
            permissions=permissions,
            agent_scope=agent_scope,
            data={"reason": "automatic", "before": prev, "after": len(current_messages)},
        )
        if on_assistant_message:
            on_assistant_message(context_manager.get_context_summary())
    return current_messages
