from __future__ import annotations

import json

from pepsicode.core.file_review import apply_reviewed_file_change
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str
from pepsicode.tools.text_edit import Edit, TextEditError, edit_snapshot
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path = req_str(input_data, "path")
    if "edits" not in input_data:
        return {"path": path, **Edit.from_input(input_data).to_input()}
    edits = json.loads(input_data["edits"]) if isinstance(input_data["edits"], str) else input_data["edits"]
    edits = [edits] if isinstance(edits, dict) else edits
    if not isinstance(edits, list) or not edits or any(not isinstance(e, dict) for e in edits):
        raise ValueError("edits must contain one or more edit objects")
    return {"path": path, "edits": [Edit.from_input(e).to_input() for e in edits]}


def _run(input_data: dict, context):
    target = resolve_tool_path(context, input_data["path"], "write")
    snapshot = FILES.snapshot(context, target, for_edit=True)
    try:
        edits = [Edit.from_input(e) for e in input_data.get("edits", [input_data])]
        next_content = edit_snapshot(snapshot.content or b"", input_data["path"], edits)
    except TextEditError as error:
        return ToolResult(False, str(error), status="error")
    return apply_reviewed_file_change(
        context, input_data["path"], target, next_content, expected_version=snapshot.version
    )


edit_file_tool = ToolDefinition(
    name="edit_file",
    description="Apply one or more non-overlapping replacements to one file after diff review. Match unique text, or set replace_all to replace every match.",
    input_schema=obj_schema(
        {
            "path": prop("string"),
            "old": prop("string"),
            "new": prop("string"),
            "replace_all": prop("boolean"),
            "edits": prop(
                "array",
                "Batch of replacements matched against the original file. Use old/new (or search/replace, oldText/newText) per entry.",
                items=obj_schema(
                    {"old": prop("string"), "new": prop("string"), "replace_all": prop("boolean")}, ["old", "new"]
                ),
            ),
        },
        ["path"],
    ),
    validator=_validate,
    run=_run,
)
