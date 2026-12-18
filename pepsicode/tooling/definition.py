"""Tool definitions and the execution binding for direct callers."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from pepsicode.cancellation import TurnCancelledError
from pepsicode.tooling_types import ToolCapability, ToolContext, ToolResult, ToolStatus

Validator = Callable[[Any], Any]
Runner = Callable[[Any, ToolContext], ToolResult]


@dataclass(slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    validator: Validator
    run: Runner
    capabilities: set[ToolCapability] = field(default_factory=set)
    max_result_size_chars: int = 4_000
    concurrency_safe: bool | Callable[[Any], bool] = False
    affects_workspace: bool | Callable[[Any], bool] | None = None
    always_loaded: bool = False
    tags: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    observation_trust: str = "unreviewed"

    def __post_init__(self):
        original = self.run
        if (module := getattr(original, "__module__", "")).startswith("pepsicode.tools."):
            from pepsicode.tools import _READ_ONLY_TOOLS

            if (module, self.name) in _READ_ONLY_TOOLS:
                self.capabilities.add(ToolCapability.READ_ONLY)

        @wraps(original)
        def scoped(arguments, context):
            from pepsicode.execution.runtime import ExecutionScope, bind_scope, bind_tool_context, current_scope

            active = (
                context.execution
                or current_scope()
                or ExecutionScope(context.cwd, context.permissions, context.cancellation_event)
            )
            if context.permissions is None:
                context.permissions = active.permissions
            op = (
                context.permissions.operation()
                if context.permissions is not None and hasattr(context.permissions, "operation")
                else nullcontext()
            )
            with bind_scope(active), bind_tool_context(context), op:
                try:
                    active.check_cancelled()
                except TurnCancelledError:
                    return ToolResult(False, "Task stopped by user.", status=ToolStatus.CANCELLED)
                return original(arguments, context)

        if hasattr(original, "__self__"):
            scoped.__self__ = original.__self__
        self.run = scoped

    @property
    def is_read_only(self) -> bool:
        return ToolCapability.READ_ONLY in self.capabilities

    def modifies_workspace(self, arguments: Any) -> bool:
        impact = self.affects_workspace(arguments) if callable(self.affects_workspace) else self.affects_workspace
        return not self.is_read_only if impact is None else bool(impact)
