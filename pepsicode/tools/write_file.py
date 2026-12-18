from __future__ import annotations

from pepsicode.core.file_review import apply_reviewed_file_change
from pepsicode.tooling import ToolDefinition
from pepsicode.tools._schema import obj_schema, prop, req_str
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path = req_str(input_data, "path")
    if not isinstance(content := input_data.get("content"), str):
        raise ValueError("content must be a string")
    return {"path": path, "content": content}


def _run(input_data: dict, context):
    return apply_reviewed_file_change(
        context, input_data["path"], resolve_tool_path(context, input_data["path"], "write"), input_data["content"]
    )


write_file_tool = ToolDefinition(
    name="write_file",
    description="Write a UTF-8 text file relative to the workspace root.",
    input_schema=obj_schema({"path": prop("string"), "content": prop("string")}, ["path", "content"]),
    validator=_validate,
    run=_run,
)
