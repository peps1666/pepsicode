from __future__ import annotations

from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema


def _validate(input_data: dict | None) -> dict:
    if input_data is not None and not isinstance(input_data, dict):
        raise ValueError("input must be an object")
    return {}


def _run(_input_data: dict, context) -> ToolResult:
    perms = context.permissions
    if perms is None or not getattr(perms, "is_plan_mode", False):
        return ToolResult(ok=False, output="exit_plan_mode is only available while Plan mode is active.")
    outcome = perms.request_plan_approval()
    msg = outcome.get("message", "Unable to finish Plan mode.")
    if outcome.get("status", "error") == "error":
        return ToolResult(ok=False, output=msg, awaitUser="interactive terminal" in msg)
    return ToolResult(ok=True, output=msg, awaitUser=True)


exit_plan_mode_tool = ToolDefinition(
    name="exit_plan_mode",
    description=(
        "Present the completed plan file (including TDD test cases for complex tasks) for user approval to switch to "
        "Build mode or request revisions in Plan mode. Call this only after the plan file is complete; it must be the "
        "only tool call in the response."
    ),
    input_schema=obj_schema({}),
    validator=_validate,
    run=_run,
    affects_workspace=False,
)
