from __future__ import annotations

from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop
from pepsicode.tools.governance_audit import audit_dependency_directions, audit_sink_rules, run_full_audit

_ACTIONS = {"full": run_full_audit, "deps": audit_dependency_directions, "sinks": audit_sink_rules}


def _validate(input_data: dict) -> dict:
    return {
        "action": enum_opt(input_data, "action", ("full", "deps", "sinks"), "full"),
        "path": input_data.get("path", "."),
    }


def _run(input_data: dict, context) -> ToolResult:
    pkg_root = FILES.checked_path(Path(context.cwd) / input_data["path"])
    if not pkg_root.exists():
        return ToolResult(ok=False, output=f"Path not found: {pkg_root}")
    if (fn := _ACTIONS.get(input_data["action"])) is None:
        return ToolResult(ok=False, output=f"Unknown action: {input_data['action']}")
    res = fn(pkg_root)
    return ToolResult(ok=res.passed, output=res.summary())


governance_audit_tool = ToolDefinition(
    name="governance_audit",
    description="Run engineering governance audit on a package. Checks dependency directions, sink rules, and compliance with governance rules. Actions: 'full' (complete audit), 'deps' (dependency directions only), 'sinks' (sink rules only).",
    input_schema=obj_schema(
        {
            "path": prop("string", "Path to package root (default: current directory)"),
            "action": prop("string", "Audit type (default: full)", enum=["full", "deps", "sinks"]),
        }
    ),
    validator=_validate,
    run=_run,
)
