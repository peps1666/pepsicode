"""Tool dispatch, permission checks, hooks and durable outcomes."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from pepsicode.cancellation import TurnCancelledError
from pepsicode.llm.cost_tracker import BudgetExceededError
from pepsicode.tooling_types import ToolContext, ToolResult, ToolStatus

logger = logging.getLogger("pepsicode.tooling")

_JOURNAL_OUTPUT_MAX_CHARS = 65_536
_FILE_MUTATION_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "patch_file",
        "modify_file",
        "delete_file",
        "notebook_edit",
        "multi_edit",
        "rename_symbol",
    }
)


def _extract_mutated_paths(tool_name: str, parsed: Any) -> list[str | None]:
    if tool_name not in _FILE_MUTATION_TOOLS or not isinstance(parsed, dict):
        return [None]
    paths: list[str | None] = []
    for key in ("path", "file_path", "notebook_path"):
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value)
    edits = parsed.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                value = item.get("path") or item.get("file_path")
                if isinstance(value, str) and value.strip():
                    paths.append(value)
    return paths or [None]


class ToolExecutor:
    def execute(self, tool_name: str, input_data: Any, context: ToolContext) -> ToolResult:
        from pepsicode.execution.runtime import bind_scope, current_scope

        context.registry = self
        scope = context.execution or current_scope()
        context.execution = scope
        if scope and context.permissions is None:
            context.permissions = scope.permissions
        context.tool_use_id = context.tool_use_id or uuid.uuid4().hex
        context.effect_state = "none"
        with bind_scope(scope):
            result = self._execute(tool_name, input_data, context)
            context.external_grant = None
            if (
                context.effect_state == "unknown" or (not result.ok and context.effect_state == "committed")
            ) and result.status not in {"cancelled", "timed_out"}:
                result.status = ToolStatus.UNKNOWN
                result.ok = False
            result.execution_id = context.tool_use_id
            if scope:
                from pepsicode.core.task_control import task_peek

                task = task_peek(context) or {}
                fingerprint = json.dumps(
                    [task.get("id"), task.get("revision"), tool_name, input_data, result.output],
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                with self._lock:
                    count = scope.repetitions.get("count", 0) + 1 if scope.repetitions.get("key") == fingerprint else 1
                    scope.repetitions.update(key=fingerprint, count=count)
                if count in scope.repeat_thresholds:
                    result.output += f"\n[Harness: {count} identical calls produced the same result. Inspect the result and choose a different approach; do not bypass permission denial or cancellation.]"
                if result.status == "unknown" or context.effect_state == "unknown":
                    scope.mark_unknown(context.tool_use_id, tool=tool_name, arguments=input_data)
                journal_output = result.output
                if len(journal_output) > _JOURNAL_OUTPUT_MAX_CHARS:
                    journal_output = (
                        journal_output[:_JOURNAL_OUTPUT_MAX_CHARS]
                        + f"\n... [journal output truncated from {len(result.output)} chars]"
                    )
                try:
                    scope.record(
                        "tool/settled",
                        call_id=context.tool_use_id,
                        tool=tool_name,
                        state=result.status or ("succeeded" if result.ok else "failed"),
                        effect_state=context.effect_state,
                        output=journal_output,
                    )
                except OSError as error:
                    scope.mark_unknown(context.tool_use_id, tool=tool_name, arguments=input_data)
                    return ToolResult(
                        False,
                        f"Execution outcome could not be committed: {type(error).__name__}; inspect state before retrying",
                        status="unknown",
                        execution_id=context.tool_use_id,
                    )
            return result

    def _execute(self, tool_name: str, input_data: Any, context: ToolContext) -> ToolResult:
        if context.cancellation_event is not None and context.cancellation_event.is_set():
            return ToolResult(ok=False, output="Task stopped by user; tool was not executed.", status="cancelled")
        tool = self.find(tool_name)
        if tool is None:
            return ToolResult(ok=False, output=f"Unknown tool: {tool_name}")

        dispatched = False
        try:
            parsed = tool.validator(input_data)
            from pepsicode.core.task_control import artifact_requirements, edit_control, task_peek

            task = task_peek(context)
            if task and not context.for_verification and tool.modifies_workspace(parsed):
                if task["read_only_request"]:
                    return ToolResult(
                        False, "User requested explanation only; mutation was not executed", status="blocked"
                    )
                if (
                    task["kind"] == "answer"
                    and not (context.permissions and context.permissions.is_plan_mode)
                    and not tool_name.startswith("mcp__")
                    and tool_name not in {"save_memory", "enter_plan_mode", "exit_plan_mode"}
                ):
                    with edit_control(context) as control:
                        current = control["task"]
                        current.update(kind="change", status="active", evidence=[])
                        current["classification"] = {
                            **current.get("classification", {}),
                            "kind": "change",
                            "source": "host_tool_effect",
                            "locked": True,
                        }
                        current["delivered_intent"] = dict(current["classification"])
                        current["revision"] += 1
                        current["admitted_revision"] = current["revision"]
                        current["required_artifacts"] = artifact_requirements(current["objective"])
                        current.setdefault("classification_history", []).append(
                            {"source": "host_tool_effect", "tool": tool_name, "revision": current["revision"]}
                        )
            if context.hooks is not None and not context.suppress_hooks:
                from pepsicode.hooks import HookContext, HookEvent

                decision = context.hooks.evaluate_pre_tool(
                    HookContext(
                        event=HookEvent.PRE_TOOL_USE,
                        cwd=context.cwd,
                        data={"tool_name": tool_name, "tool_input": parsed},
                        metadata=self._hook_metadata(context),
                    )
                )
                if not decision.allowed:
                    reason = decision.reason or "blocked by a pre-tool hook"
                    return ToolResult(
                        ok=False, output=f"Hook '{decision.hook_id}' denied {tool_name}: {reason}", status="blocked"
                    )

            permissions = context.permissions
            if permissions is not None and hasattr(permissions, "ensure_tool_allowed"):
                decision = permissions.ensure_tool_allowed(tool, parsed)
                if tool_name.startswith("mcp__") and not tool.is_read_only and getattr(decision, "is_allowed", False):
                    context.external_grant = (tool_name, json.dumps(parsed, sort_keys=True, ensure_ascii=False))
            if context.cancellation_event is not None and context.cancellation_event.is_set():
                return ToolResult(ok=False, output="Task stopped by user; tool was not executed.", status="cancelled")
            affects_workspace = tool.modifies_workspace(parsed)
            if context.execution and context.execution.has_unknown and affects_workspace:
                return ToolResult(
                    False, "Inspect the previous unknown operation before further changes", status="blocked"
                )
            if context.execution:
                from pepsicode.execution.runtime import run_policy_checkpoint

                context.execution.check_cancelled()
                run_policy_checkpoint(context.execution, kind="tool", tool=tool_name, mutating=affects_workspace)
                context.execution.record(
                    "tool/started",
                    call_id=context.tool_use_id,
                    tool=tool_name,
                    arguments=parsed,
                    mutating=affects_workspace,
                )
            # Count before execution: an integration can write and then raise.
            if affects_workspace:
                self.record_mutations(1, _extract_mutated_paths(tool_name, parsed))
            dispatched = True
            result = tool.run(parsed, context)
            if context.hooks is not None and not context.suppress_hooks:
                from pepsicode.hooks import HookContext, HookEvent

                try:
                    context.hooks.emit(
                        HookEvent.POST_TOOL_USE,
                        HookContext(
                            event=HookEvent.POST_TOOL_USE,
                            cwd=context.cwd,
                            data={
                                "tool_name": tool_name,
                                "tool_input": parsed,
                                "tool_output": result.output,
                                "result": {"ok": result.ok, "output": result.output},
                                "is_error": not result.ok,
                            },
                            metadata=self._hook_metadata(context),
                        ),
                    )
                except Exception as hook_error:  # noqa: BLE001 - preserve a completed tool result
                    logger.warning("Post-tool hook failed for %s: %s", tool_name, hook_error)
            return result
        except (KeyboardInterrupt, SystemExit):
            # 这些异常应该向上传播，不应该被捕获
            raise
        except BudgetExceededError:
            raise
        except TurnCancelledError as error:
            return ToolResult(False, str(error), status="cancelled")
        except Exception as error:  # noqa: BLE001
            from pepsicode.execution.filesystem import StaleFileError

            if context.hooks is not None and not context.suppress_hooks:
                from pepsicode.hooks import HookContext, HookEvent

                try:
                    context.hooks.emit(
                        HookEvent.ERROR,
                        HookContext(
                            event=HookEvent.ERROR,
                            cwd=context.cwd,
                            data={
                                "error": str(error),
                                "error_type": type(error).__name__,
                                "tool_name": tool_name,
                                "tool_input": input_data,
                            },
                            metadata=self._hook_metadata(context),
                        ),
                    )
                except Exception as hook_error:  # noqa: BLE001 - preserve the original tool failure
                    logger.warning("Error hook failed for %s: %s", tool_name, hook_error)
            return ToolResult(
                ok=False,
                output=f"{type(tool).__name__} error: {error}"
                + (
                    "; earlier file changes may already have committed; inspect state before retrying"
                    if context.effect_state == "committed"
                    else ""
                ),
                status="unknown"
                if context.effect_state == "committed"
                else "blocked"
                if isinstance(error, (PermissionError, StaleFileError))
                else "unknown"
                if dispatched and not tool.is_read_only
                else "error",
            )

    @staticmethod
    def _hook_metadata(context: ToolContext) -> dict[str, Any]:
        mode = getattr(context.permissions, "mode", "default")
        return {
            "permission_mode": getattr(mode, "value", str(mode)),
            "agent_scope": context.agent_scope,
            "tool_use_id": context.tool_use_id,
            "call_index": context.call_index,
        }
