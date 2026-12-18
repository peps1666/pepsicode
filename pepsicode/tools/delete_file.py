from __future__ import annotations

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str


def _validate(input_data: dict) -> dict:
    return {"path": req_str(input_data, "path")}


def _run(input_data: dict, context) -> ToolResult:
    FILES.delete(context, input_data["path"])
    return ToolResult(True, f"Deleted file: {input_data['path']}")


delete_file_tool = ToolDefinition(
    name="delete_file",
    description="Delete one existing regular file inside the workspace, with a deletion preview for approval.",
    input_schema=obj_schema({"path": prop("string", "Path of the workspace file to delete.")}, ["path"]),
    validator=_validate,
    run=_run,
)
