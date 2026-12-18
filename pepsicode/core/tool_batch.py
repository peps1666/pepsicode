"""Dispatch tools and project ordered results into agent history."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from pepsicode.context.context_artifacts import ContextArtifactStore, prepare_tool_result
from pepsicode.context.context_manager import ContextManager
from pepsicode.execution.runtime import current_scope
from pepsicode.hooks import HookEngine
from pepsicode.logging_config import get_logger
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry, ToolResult, ToolStatus
from pepsicode.types import AgentStep, ChatMessage

if TYPE_CHECKING:
    from pepsicode.core.turn_response import _TurnLoopState

logger = get_logger("agent_loop")
MAX_PARALLEL_TOOLS = 8


def _is_concurrency_safe(tools: ToolRegistry, tool_name: str, arguments: Any = None) -> bool:
    if not (tool := tools.find(tool_name)):
        return False
    try:
        return bool(
            tool.concurrency_safe(tool.validator(arguments))
            if callable(tool.concurrency_safe)
            else tool.concurrency_safe
        )
    except Exception:
        return False


def _tool_recovery_nudge(calls, results):
    failed = [
        c["toolName"]
        for c, r in zip(calls, results, strict=False)
        if not r.ok and r.status not in {"blocked", "cancelled"} and not r.awaitUser
    ]
    if not failed:
        return None
    return {
        "role": "user",
        "internal": True,
        "content": (
            f"A tool failed ({', '.join(failed)}). Inspect the returned error and continue the user's task "
            "by correcting arguments, checking the current state, or choosing another appropriate tool. "
            "Do not blindly repeat a write or command: check whether it partially completed first. "
            "Do not bypass a permission denial or cancellation. If recovery requires user input, "
            "explain the concrete blocker and what is still incomplete; never claim the failed operation succeeded."
        ),
    }


def _execute_calls_in_order(
    calls: Sequence[dict[str, Any]],
    tools: ToolRegistry,
    context: ToolContext,
    on_tool_start: Callable[[str, dict[str, Any]], None] | None,
    on_tool_result: Callable[[str, str, bool], None] | None,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
):
    def notify(name, data):
        if on_tool_event:
            try:
                on_tool_event(name, data)
            except Exception as error:  # noqa: BLE001
                logger.debug("Tool observer failed: %s", type(error).__name__)

    def execute(k, rejected=None):
        call, started_at, clock = calls[k], int(time.time() * 1000), time.monotonic()
        common = {"tool": call["toolName"], "call_id": str(call.get("id", "")), "started_at": started_at}
        notify("tool/call", {**common, "input": call["input"], "status": "running"})
        result = (
            rejected
            if rejected is not None
            else tools.execute(
                call["toolName"], call["input"], replace(context, tool_use_id=str(call.get("id", "")), call_index=k)
            )
        )
        dur = max(0, round((time.monotonic() - clock) * 1000))
        status = result.status or ("completed" if result.ok else "failed")
        call["_telemetry"] = {
            "startedAt": started_at,
            "durationMs": dur,
            "toolStatus": status,
            "exitCode": result.exit_code,
        }
        notify(
            "tool/result",
            {
                **common,
                "output": result.output,
                "is_error": not result.ok,
                "status": status,
                "duration_ms": dur,
                "exit_code": result.exit_code,
                **({"details": result.details} if result.details is not None else {}),
            },
        )
        return result

    def start(k):
        if on_tool_start and not on_tool_event:
            on_tool_start(calls[k]["toolName"], calls[k]["input"])

    def finish(k, result):
        if on_tool_result and not on_tool_event:
            on_tool_result(calls[k]["toolName"], result.output, not result.ok)

    results: list = [None] * len(calls)
    if len(calls) > 1 and any(c.get("toolName") == "exit_plan_mode" for c in calls):
        blocked = ToolResult(
            False,
            "exit_plan_mode must be the only tool call in its response; no tools were executed.",
            status=ToolStatus.BLOCKED,
        )
        for k in range(len(calls)):
            start(k)
            results[k] = execute(k, blocked)
            finish(k, results[k])
        return results
    idx = 0
    while idx < len(calls):
        run, cur = [], idx
        while cur < len(calls) and _is_concurrency_safe(tools, calls[cur]["toolName"], calls[cur]["input"]):
            run.append(cur)
            cur += 1
        if len(run) > 1:
            for k in run:
                start(k)
            with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_TOOLS, len(run))) as pool:
                futs = {k: pool.submit(copy_context().run, execute, k) for k in run}
                for k in run:
                    results[k] = futs[k].result()
                    finish(k, results[k])
            idx = cur
        else:
            start(idx)
            results[idx] = execute(idx)
            finish(idx, results[idx])
            idx += 1
    return results


def _execute_tool_step(
    next_step: AgentStep,
    current_messages: list[ChatMessage],
    state: _TurnLoopState,
    *,
    tools: ToolRegistry,
    cwd: str,
    permissions: PermissionManager | None,
    hook_engine: HookEngine | None,
    agent_scope: str,
    memory: Any | None,
    cancellation_event: Any | None,
    context_manager: ContextManager | None,
    artifact_store: ContextArtifactStore,
    on_tool_start: Callable[[str, dict], None] | None,
    on_tool_result: Callable[[str, str, bool], None] | None,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None,
    execute_calls: Callable = _execute_calls_in_order,
) -> ToolResult | None:
    current_messages.extend(
        {"role": "assistant_tool_call", "toolUseId": c["id"], "toolName": c["toolName"], "input": c["input"]}
        for c in next_step.calls
    )
    ctx = ToolContext(
        cwd=cwd,
        execution=current_scope(),
        permissions=permissions,
        hooks=hook_engine,
        agent_scope=agent_scope,
        memory=memory,
        cancellation_event=cancellation_event,
    )
    raw_calls = cast(Sequence[dict[str, Any]], next_step.calls)
    results = execute_calls(raw_calls, tools, ctx, on_tool_start, on_tool_result, on_tool_event)
    await_res = None
    for call, res in zip(raw_calls, results, strict=False):
        state.saw_tool_result = True
        if not res.ok:
            state.tool_error_count += 1
        tool = tools.find(call["toolName"])
        bounded = prepare_tool_result(
            tool_name=call["toolName"],
            output=res.output,
            budget_chars=tool.max_result_size_chars if tool is not None else 4_000,
            artifact_store=artifact_store,
        )
        current_messages.append(
            cast(
                ChatMessage,
                {
                    "role": "tool_result",
                    "toolUseId": call["id"],
                    "toolName": call["toolName"],
                    "content": bounded,
                    "isError": not res.ok,
                    **call.get("_telemetry", {}),
                },
            )
        )
        if context_manager is not None:
            context_manager.observe_tool_result(
                call["toolName"],
                call.get("input") or {},
                res.output if call["toolName"] == "rename_symbol" else bounded,
                res.ok,
                status=res.status,
            )
        if res.awaitUser and await_res is None:
            await_res = res
    if await_res is None and (guidance := _tool_recovery_nudge(next_step.calls, results)):
        current_messages.append(guidance)
    return await_res
