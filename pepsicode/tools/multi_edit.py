from __future__ import annotations

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import bool_opt, obj_schema, prop
from pepsicode.workspace import resolve_tool_path

_ICONS = {"success": "[OK]", "error": "[X]", "warning": "[!]", "dry_run": "🔍"}


def _validate(input_data: dict) -> dict:
    changes = input_data.get("changes")
    if not isinstance(changes, list):
        raise ValueError("changes must be a list")
    if not changes:
        raise ValueError("changes cannot be empty")
    for i, ch in enumerate(changes):
        if not isinstance(ch, dict):
            raise ValueError(f"changes[{i}] must be an object")
        if "file" not in ch:
            raise ValueError(f"changes[{i}] must have a 'file' field")
        if "old" not in ch or "new" not in ch:
            raise ValueError(f"changes[{i}] must have 'old' and 'new' fields")
    return {"changes": changes, "dry_run": bool_opt(input_data, "dry_run")}


def _run(input_data: dict, context) -> ToolResult:
    changes, dry_run = input_data["changes"], input_data["dry_run"]
    results: list[dict[str, str]] = []
    success_count = error_count = total_changes = 0
    for ch in changes:
        file_path = resolve_tool_path(context, ch["file"], "read" if dry_run else "write")
        old_text, new_text = ch["old"], ch["new"]
        if not file_path.exists():
            results.append({"file": ch["file"], "status": "error", "message": f"File not found: {file_path}"})
            error_count += 1
            continue
        try:
            snapshot = FILES.snapshot(context, file_path, for_edit=not dry_run)
            content = snapshot.text
        except Exception as e:
            results.append({"file": ch["file"], "status": "error", "message": f"Read error: {e}"})
            error_count += 1
            continue
        occurrences = content.count(old_text)
        if occurrences == 0:
            results.append(
                {"file": ch["file"], "status": "warning", "message": "Pattern not found", "old_preview": old_text[:50]}
            )
            continue
        total_changes += occurrences
        if dry_run:
            results.append(
                {
                    "file": ch["file"],
                    "status": "dry_run",
                    "message": f"Would replace {occurrences} occurrence(s)",
                    "old_preview": old_text[:50],
                    "new_preview": new_text[:50],
                }
            )
            continue
        try:
            FILES.write_text(context, file_path, content.replace(old_text, new_text), expected=snapshot.version)
            results.append(
                {
                    "file": ch["file"],
                    "status": "success",
                    "message": f"Replaced {occurrences} occurrence(s)",
                    "old_preview": old_text[:50],
                    "new_preview": new_text[:50],
                }
            )
            success_count += 1
        except Exception as e:
            results.append({"file": ch["file"], "status": "error", "message": f"Write error: {e}"})
            error_count += 1
    lines = [
        "Multi-File Edit Result",
        "=" * 50,
        "",
        *(["🔍 DRY RUN - No files were modified", ""] if dry_run else []),
        "Summary:",
        f"  Files processed: {len(changes)}",
        f"  Successful: {success_count}",
        f"  Errors: {error_count}",
        f"  Total replacements: {total_changes}",
        "",
    ]
    for r in results:
        lines.extend([f"{_ICONS.get(r['status'], '?')} {r['file']}", f"   {r['message']}"])
        if "old_preview" in r:
            lines.append(f"   Old: {r['old_preview']}...")
        if "new_preview" in r:
            lines.append(f"   New: {r['new_preview']}...")
        lines.append("")
    if not dry_run and success_count > 0:
        lines.append("💡 Tip: Run your tests to verify the changes work correctly.")
    return ToolResult(ok=error_count == 0, output="\n".join(lines))


multi_edit_tool = ToolDefinition(
    name="multi_edit",
    description="Edit multiple files at once by finding and replacing text patterns. Supports dry-run mode to preview changes before applying. Use this for cross-file refactoring like renaming, moving code, or updating imports.",
    input_schema=obj_schema(
        {
            "changes": prop(
                "array",
                "List of changes to apply. Each change: {file, old, new}",
                items=obj_schema(
                    {
                        "file": prop("string", "File path relative to workspace"),
                        "old": prop("string", "Text to find"),
                        "new": prop("string", "Text to replace with"),
                    },
                    ["file", "old", "new"],
                ),
            ),
            "dry_run": prop("boolean", "If true, only preview changes without modifying files (default: false)"),
        },
        ["changes"],
    ),
    validator=_validate,
    run=_run,
)
