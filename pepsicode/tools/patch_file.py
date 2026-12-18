from __future__ import annotations

from pepsicode.core.file_review import apply_reviewed_file_change
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str
from pepsicode.tools.text_edit import Edit, TextEditError, edit_snapshot
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path, replacements, patch = req_str(input_data, "path"), input_data.get("replacements"), input_data.get("patch")
    if replacements is None:
        if not isinstance(patch, str) or not patch:
            raise ValueError("patch must be a string")
        replacements = [{"search": patch, "replace": ""}]
    if not isinstance(replacements, list) or not replacements:
        raise ValueError("replacements must be a non-empty list")
    if any(not isinstance(r, dict) for r in replacements):
        raise ValueError("replacement entries must be objects")
    return {"path": path, "replacements": [Edit.from_input(r).to_input() for r in replacements]}


def _run(input_data: dict, context):
    target = resolve_tool_path(context, input_data["path"], "write")
    snapshot = FILES.snapshot(context, target, for_edit=True)
    edits = [Edit.from_input(e) for e in input_data["replacements"]]
    try:
        content = edit_snapshot(snapshot.content or b"", input_data["path"], edits, allow_dependencies=True)
    except TextEditError as error:
        return ToolResult(False, str(error), status="error")
    result = apply_reviewed_file_change(context, input_data["path"], target, content, expected_version=snapshot.version)
    if not result.ok:
        return result
    applied = [f"#{i} {'replaceAll' if e.replace_all else 'replaceOnce'}" for i, e in enumerate(edits, 1)]
    return ToolResult(
        ok=True, output=f"Patched {input_data['path']} with {len(applied)} replacement(s): {', '.join(applied)}"
    )


patch_file_tool = ToolDefinition(
    name="patch_file",
    description="Apply multiple text replacements to one file in a single operation. Use unique search text or set replaceAll.",
    input_schema=obj_schema(
        {
            "path": prop("string"),
            "replacements": prop(
                "array",
                items=obj_schema(
                    {"search": prop("string"), "replace": prop("string"), "replaceAll": prop("boolean")},
                    ["search", "replace"],
                ),
            ),
        },
        ["path", "replacements"],
    ),
    validator=_validate,
    run=_run,
)
