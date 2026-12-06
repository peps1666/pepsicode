from __future__ import annotations

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult


def _validate(input_data: dict) -> dict:
    path = input_data.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    return {"path": path}


def _run(input_data: dict, context) -> ToolResult:
    path = input_data["path"]
    FILES.delete(context, path)
    return ToolResult(True, f"Deleted file: {path}")


delete_file_tool = ToolDefinition(
    name="delete_file",
    description="Delete one existing regular file inside the workspace, with a deletion preview for approval.",
    input_schema={
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Path of the workspace file to delete."}},
        "required": ["path"],
    },
    validator=_validate,
    run=_run,
)
