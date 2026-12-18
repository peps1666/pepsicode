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
    paths: list[str | None] = [
        v for k in ("path", "file_path", "notebook_path") if isinstance(v := parsed.get(k), str) and v.strip()
    ]
    if isinstance(edits := parsed.get("edits"), list):
        for item in edits:
            if (
                isinstance(item, dict)
                and isinstance(v := (item.get("path") or item.get("file_path")), str)
                and v.strip()
            ):
                paths.append(v)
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
                result.status, result.ok = ToolStatus.UNKNOWN, False
            result.execution_id = context.tool_use_id
            if scope:
                from pepsicode.core.task_control import task_peek

                task = task_peek(context) or {}
                fp = json.dumps(
                    [task.get("id"), task.get("revision"), tool_name, input_data, result.output],
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                with self._lock:
                    count = scope.repetitions.get("count", 0) + 1 if scope.repetitions.get("key") == fp else 1
                    scope.repetitions.update(key=fp, count=count)
                if count in scope.repeat_thresholds:
                    result.output += f"\n[Harness: {count} identical calls produced the same result. Inspect the result and choose a different approach; do not bypass permission denial or cancellation.]"
                if result.status == "unknown" or context.effect_state == "unknown":
                    scope.mark_unknown(context.tool_use_id, tool=tool_name, arguments=input_data)
                j_out = result.output
                if len(j_out) > _JOURNAL_OUTPUT_MAX_CHARS:
                    j_out = (
                        j_out[:_JOURNAL_OUTPUT_MAX_CHARS]
                        + f"\n... [journal output truncated from {len(result.output)} chars]"
                    )
                try:
                    scope.record(
                        "tool/settled",
                        call_id=context.tool_use_id,
                        tool=tool_name,
                        state=result.status or ("succeeded" if result.ok else "failed"),
                        effect_state=context.effect_state,
                        output=j_out,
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

    def _emit_hook_safe(
        self, context: ToolContext, event_name: str, tool_name: str, data: dict[str, Any], label: str
    ) -> None:
        if context.hooks is None or context.suppress_hooks:
            return
        from pepsicode.hooks import HookContext, HookEvent

        event = getattr(HookEvent, event_name)
        try:
            context.hooks.emit(
                event, HookContext(event=event, cwd=context.cwd, data=data, metadata=self._hook_metadata(context))
            )
        except Exception as hook_error:  # noqa: BLE001
            logger.warning("%s hook failed for %s: %s", label, tool_name, hook_error)

    def _execute(self, tool_name: str, input_data: Any, context: ToolContext) -> ToolResult:
        if context.cancellation_event is not None and context.cancellation_event.is_set():
            return ToolResult(ok=False, output="Task stopped by user; tool was not executed.", status="cancelled")
        if (tool := self.find(tool_name)) is None:
            return ToolResult(ok=False, output=f"Unknown tool: {tool_name}")

        dispatched = False
        try:
            parsed = tool.validator(input_data)
            from pepsicode.core.task_control import artifact_requirements, edit_control, task_peek

            task = task_peek(context)
            affects_workspace = tool.modifies_workspace(parsed)
            if task and not context.for_verification and affects_workspace:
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
                        cur = control["task"]
                        cur.update(kind="change", status="active", evidence=[])
                        cur["classification"] = {
                            **cur.get("classification", {}),
                            "kind": "change",
                            "source": "host_tool_effect",
                            "locked": True,
                        }
                        cur["delivered_intent"] = dict(cur["classification"])
                        cur["revision"] += 1
                        cur["admitted_revision"] = cur["revision"]
                        cur["required_artifacts"] = artifact_requirements(cur["objective"])
                        cur.setdefault("classification_history", []).append(
                            {"source": "host_tool_effect", "tool": tool_name, "revision": cur["revision"]}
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
                    return ToolResult(
                        ok=False,
                        output=f"Hook '{decision.hook_id}' denied {tool_name}: {decision.reason or 'blocked by a pre-tool hook'}",
                        status="blocked",
                    )

            if (perms := context.permissions) is not None and hasattr(perms, "ensure_tool_allowed"):
                decision = perms.ensure_tool_allowed(tool, parsed)
                if tool_name.startswith("mcp__") and not tool.is_read_only and getattr(decision, "is_allowed", False):
                    context.external_grant = (tool_name, json.dumps(parsed, sort_keys=True, ensure_ascii=False))
            if context.cancellation_event is not None and context.cancellation_event.is_set():
                return ToolResult(ok=False, output="Task stopped by user; tool was not executed.", status="cancelled")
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
            if affects_workspace:
                self.record_mutations(1, _extract_mutated_paths(tool_name, parsed))
            dispatched = True
            result = tool.run(parsed, context)
            self._emit_hook_safe(
                context,
                "POST_TOOL_USE",
                tool_name,
                {
                    "tool_name": tool_name,
                    "tool_input": parsed,
                    "tool_output": result.output,
                    "result": {"ok": result.ok, "output": result.output},
                    "is_error": not result.ok,
                },
                "Post-tool",
            )
            return result
        except (KeyboardInterrupt, SystemExit, BudgetExceededError):
            raise
        except TurnCancelledError as error:
            return ToolResult(False, str(error), status="cancelled")
        except Exception as error:  # noqa: BLE001
            from pepsicode.execution.filesystem import StaleFileError

            self._emit_hook_safe(
                context,
                "ERROR",
                tool_name,
                {
                    "error": str(error),
                    "error_type": type(error).__name__,
                    "tool_name": tool_name,
                    "tool_input": input_data,
                },
                "Error",
            )
            suffix = (
                "; earlier file changes may already have committed; inspect state before retrying"
                if context.effect_state == "committed"
                else ""
            )
            status = (
                "unknown"
                if context.effect_state == "committed"
                else "blocked"
                if isinstance(error, (PermissionError, StaleFileError))
                else "unknown"
                if dispatched and not tool.is_read_only
                else "error"
            )
            return ToolResult(ok=False, output=f"{type(tool).__name__} error: {error}{suffix}", status=status)

    @staticmethod
    def _hook_metadata(context: ToolContext) -> dict[str, Any]:
        mode = getattr(context.permissions, "mode", "default")
        return {
            "permission_mode": getattr(mode, "value", str(mode)),
            "agent_scope": context.agent_scope,
            "tool_use_id": context.tool_use_id,
            "call_index": context.call_index,
        }
