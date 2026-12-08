from __future__ import annotations

import json

from pepsicode.core.file_review import apply_reviewed_file_change
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools.text_edit import Edit, TextEditError, edit_snapshot
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path = input_data.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    if "edits" not in input_data:
        return {"path": path, **Edit.from_input(input_data).to_input()}
    edits = input_data["edits"]
    if isinstance(edits, str):
        edits = json.loads(edits)
    if isinstance(edits, dict):
        edits = [edits]
    if not isinstance(edits, list) or not edits or any(not isinstance(edit, dict) for edit in edits):
        raise ValueError("edits must contain one or more edit objects")
    return {"path": path, "edits": [Edit.from_input(edit).to_input() for edit in edits]}


def _run(input_data: dict, context):
    target = resolve_tool_path(context, input_data["path"], "write")
    snapshot = FILES.snapshot(context, target, for_edit=True)
    try:
        edits = [Edit.from_input(entry) for entry in input_data.get("edits", [input_data])]
        next_content = edit_snapshot(snapshot.content or b"", input_data["path"], edits)
    except TextEditError as error:
        return ToolResult(False, str(error), status="error")
    return apply_reviewed_file_change(
        context, input_data["path"], target, next_content, expected_version=snapshot.version
    )


edit_file_tool = ToolDefinition(
    name="edit_file",
    description="Apply one or more non-overlapping replacements to one file after diff review. Match unique text, or set replace_all to replace every match.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
            "replace_all": {"type": "boolean"},
            "edits": {
                "type": "array",
                "description": "Batch of replacements matched against the original file. Use old/new (or search/replace, oldText/newText) per entry.",
                "items": {
                    "type": "object",
                    "properties": {
                        "old": {"type": "string"},
                        "new": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["old", "new"],
                },
            },
        },
        "required": ["path"],
    },
    validator=_validate,
    run=_run,
)
