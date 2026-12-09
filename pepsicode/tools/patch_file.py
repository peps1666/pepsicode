from __future__ import annotations

from pepsicode.core.file_review import apply_reviewed_file_change
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools.text_edit import Edit, TextEditError, edit_snapshot
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path = input_data.get("path")
    replacements = input_data.get("replacements")
    patch = input_data.get("patch")
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    if replacements is None:
        if not isinstance(patch, str) or not patch:
            raise ValueError("patch must be a string")
        replacements = [{"search": patch, "replace": ""}]
    if not isinstance(replacements, list) or not replacements:
        raise ValueError("replacements must be a non-empty list")
    normalized = []
    for replacement in replacements:
        if not isinstance(replacement, dict):
            raise ValueError("replacement entries must be objects")
        normalized.append(Edit.from_input(replacement).to_input())
    return {"path": path, "replacements": normalized}


def _run(input_data: dict, context):
    target = resolve_tool_path(context, input_data["path"], "write")
    snapshot = FILES.snapshot(context, target, for_edit=True)
    edits = [Edit.from_input(entry) for entry in input_data["replacements"]]
    try:
        content = edit_snapshot(snapshot.content or b"", input_data["path"], edits, allow_dependencies=True)
    except TextEditError as error:
        return ToolResult(False, str(error), status="error")
    result = apply_reviewed_file_change(context, input_data["path"], target, content, expected_version=snapshot.version)
    if not result.ok:
        return result
    applied = [f"#{index} {'replaceAll' if edit.replace_all else 'replaceOnce'}" for index, edit in enumerate(edits, 1)]
    return ToolResult(
        ok=True,
        output=f"Patched {input_data['path']} with {len(applied)} replacement(s): {', '.join(applied)}",
    )


patch_file_tool = ToolDefinition(
    name="patch_file",
    description="Apply multiple text replacements to one file in a single operation. Use unique search text or set replaceAll.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "replacements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "search": {"type": "string"},
                        "replace": {"type": "string"},
                        "replaceAll": {"type": "boolean"},
                    },
                    "required": ["search", "replace"],
                },
            },
        },
        "required": ["path", "replacements"],
    },
    validator=_validate,
    run=_run,
)
