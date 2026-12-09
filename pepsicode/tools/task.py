"""Expose scoped sub-agent execution as the Task tool."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pepsicode.agents.loader import get_default_loader
from pepsicode.agents.runner import (
    _AGENT_TYPES,
    _is_read_only_agent,
    _load_agent_definition,
    run_sub_agent,
    sub_agent_tool_pool,
)
from pepsicode.agents.runner import _FALLBACK_FACTORIES as _FALLBACK_FACTORIES
from pepsicode.agents.runner import _persist_trace as _persist_trace
from pepsicode.agents.runner import _runtime_for_agent as _runtime_for_agent
from pepsicode.agents.trace import TraceManager
from pepsicode.tooling import ToolContext, ToolDefinition, ToolRegistry, ToolResult


def __getattr__(name: str) -> Any:
    if name == "_SUB_AGENT_TOOL_POOL":
        return sub_agent_tool_pool()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def create_task_tool(
    cwd: str,
    runtime: dict[str, Any] | None,
    model_factory: Callable[[ToolRegistry], Any] | None = None,
    *,
    cost_tracker: Any | None = None,
    trace_manager: TraceManager | None = None,
    parent_trace_id: str | None = None,
    on_tool_start: Callable[[str, dict], None] | None = None,
    on_tool_result: Callable[[str, str, bool], None] | None = None,
    on_tool_event: Callable[[str, dict], None] | None = None,
    attempt: dict | None = None,
    worker_runner: Callable | None = None,
) -> ToolDefinition:
    """Build the Task tool.

    ``model_factory(registry) -> ModelAdapter`` lets callers inject a model
    (tests use a mock).  When omitted and a runtime is configured, a fresh
    Anthropic adapter bound to the sub-agent's restricted registry is used.

    When ``cost_tracker`` and ``trace_manager`` are provided the sub-agent's
    token usage and tool calls are recorded -- both on the trace node and on
    the shared cost tracker so the parent session's budget guard sees them.
    ``on_tool_start`` / ``on_tool_result`` are forwarded to the sub-agent loop
    so callers can surface sub-agent progress to the user.
    """

    fallback_trace = trace_manager or TraceManager()

    def _validate(input_data: dict) -> dict:
        agent_type = str(input_data.get("agent_type", "explore")).strip().lower()
        if not agent_type:
            raise ValueError("agent_type must not be empty")
        if _load_agent_definition(agent_type, cwd) is None:
            available = sorted(set(_AGENT_TYPES) | set(get_default_loader(cwd).list_names()))
            raise ValueError(f"unknown agent_type {agent_type!r}; available agents: {available}")
        task = input_data.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task is required")
        return {"agent_type": agent_type, "task": task.strip()}

    def _run(parsed: dict, context: ToolContext) -> ToolResult:
        try:
            result = run_sub_agent(
                parsed,
                context,
                cwd=cwd,
                runtime=runtime,
                model_factory=model_factory,
                cost_tracker=cost_tracker,
                fallback_trace=fallback_trace,
                parent_trace_id=parent_trace_id,
                on_tool_start=on_tool_start,
                on_tool_result=on_tool_result,
                on_tool_event=on_tool_event,
                attempt=attempt,
                worker_runner=worker_runner,
                load_definition=_load_agent_definition,
            )
        except Exception as error:  # noqa: BLE001 -- preserve the child execution's own recovery records
            result = ToolResult(ok=False, output=f"Sub-agent failed: {error}", status="failed")
        if result.details is None:
            result.details = {
                "kind": "subagent",
                "agent": parsed["agent_type"],
                "status": result.status.value if result.status else ("completed" if result.ok else "failed"),
                "report_is_acceptance_evidence": False,
            }
        return result

    return ToolDefinition(
        name="task",
        concurrency_safe=lambda value: value["agent_type"] in {"explore", "plan"},
        affects_workspace=lambda value: not _is_read_only_agent(value, cwd),
        description=(
            "Delegate a scoped task to an isolated sub-agent that runs in its own "
            "context window and returns a summary. Use 'explore' for read-only "
            "investigation or 'general' for bounded implementation. Custom agents "
            "can provide independent review. Use for broad codebase "
            "exploration or self-contained subtasks to keep the main context lean."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "agent_type": {
                    "type": "string",
                    "description": "Built-in or project/user-defined markdown agent name",
                },
                "task": {"type": "string", "description": "Self-contained task description for the sub-agent"},
            },
            "required": ["task"],
        },
        validator=_validate,
        run=_run,
    )
