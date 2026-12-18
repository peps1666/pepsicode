from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from pepsicode.core.file_review import build_unified_diff
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, int_range, obj_schema, prop


def _unified_diff(path: str, before: str, after: str, context_lines: int) -> str:
    old_lines, new_lines = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if context_lines == 3 and all(
        line.endswith("\n") and not line.endswith("\r\n") for lines in (old_lines, new_lines) for line in lines
    ):
        return build_unified_diff(path, before, after) + "\n"
    return "".join(
        difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}", n=context_lines)
    )


def _generate_inline_diff(old_content: str, new_content: str, context_lines: int = 3) -> list[dict[str, Any]]:
    old_lines, new_lines = old_content.splitlines(), new_content.splitlines()
    return [
        {
            "type": tag,
            "old_start": i1,
            "old_end": i2,
            "new_start": j1,
            "new_end": j2,
            "old_lines": old_lines[i1:i2],
            "new_lines": new_lines[j1:j2],
        }
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes()
        if tag != "equal"
    ]


def _validate(input_data: dict) -> dict:
    files = input_data.get("files")
    if not isinstance(files, list):
        raise ValueError("files must be a list")
    if not files:
        raise ValueError("files cannot be empty")
    for i, entry in enumerate(files):
        if not isinstance(entry, dict):
            raise ValueError(f"files[{i}] must be an object")
        if "path" not in entry:
            raise ValueError(f"files[{i}] must have a 'path' field")
        if "before" not in entry and "after" not in entry:
            raise ValueError(f"files[{i}] must have 'before' or 'after' field")
    return {
        "files": files,
        "context_lines": int_range(input_data, "context_lines", 1, 10, 3),
        "format": enum_opt(input_data, "format", ("unified", "inline", "stat"), "unified"),
    }


def _load_content(value: str, file_path: Path) -> str:
    if value != "__file__":
        return value
    return FILES.read_text(file_path) if file_path.exists() else ""


def _run(input_data: dict, context) -> ToolResult:
    files, context_lines, format_type = input_data["files"], input_data["context_lines"], input_data["format"]
    cwd = Path(context.cwd)
    all_diffs: list[dict[str, str]] = []
    total_additions = total_deletions = files_with_changes = 0
    for entry in files:
        file_path = cwd / entry["path"]
        old_content = _load_content(entry.get("before", ""), file_path)
        new_content = _load_content(entry.get("after", ""), file_path)
        if old_content == new_content:
            all_diffs.append({"file": entry["path"], "status": "unchanged", "diff": ""})
            continue
        files_with_changes += 1
        if format_type == "stat":
            old_n = old_content.count("\n") + 1 if old_content else 0
            new_n = new_content.count("\n") + 1 if new_content else 0
            additions, deletions = max(0, new_n - old_n), max(0, old_n - new_n)
            total_additions += additions
            total_deletions += deletions
            diff_text = f"{entry['path']}: +{additions} -{deletions} lines"
        elif format_type == "inline":
            diff_lines = [f"\U0001f4c4 {entry['path']}", ""]
            for ch in _generate_inline_diff(old_content, new_content, context_lines)[:10]:
                if ch["type"] == "replace":
                    diff_lines.append(f"  L{ch['old_start'] + 1} → L{ch['new_start'] + 1}:")
                elif ch["type"] == "delete":
                    diff_lines.append(f"  L{ch['old_start'] + 1}: DELETED")
                elif ch["type"] == "insert":
                    diff_lines.append(f"  L{ch['new_start'] + 1}: INSERTED")
                if ch["type"] in ("replace", "delete"):
                    diff_lines.extend(f"    - {line}" for line in ch["old_lines"])
                if ch["type"] in ("replace", "insert"):
                    diff_lines.extend(f"    + {line}" for line in ch["new_lines"])
                diff_lines.append("")
            diff_text = "\n".join(diff_lines)
        else:
            diff_text = _unified_diff(entry["path"], old_content, new_content, context_lines)
            for line in diff_text.split("\n"):
                if line.startswith("+") and not line.startswith("+++"):
                    total_additions += 1
                elif line.startswith("-") and not line.startswith("---"):
                    total_deletions += 1
        all_diffs.append({"file": entry["path"], "status": "changed", "diff": diff_text})
    lines = [
        "🔍 Diff Viewer",
        "=" * 70,
        "",
        f"Files compared: {len(files)}",
        f"Files with changes: {files_with_changes}",
    ]
    if format_type == "stat":
        lines.extend([f"Total additions: +{total_additions} lines", f"Total deletions: -{total_deletions} lines"])
    lines.extend(["", "-" * 70, ""])
    for d in all_diffs:
        lines.extend([f"✓ {d['file']} (no changes)"] if d["status"] == "unchanged" else [f"📋 {d['file']}", d["diff"]])
        lines.extend(["", "-" * 70, ""])
    if files_with_changes == 0:
        lines.append("✓ All files are identical. No differences found.")
    return ToolResult(ok=True, output="\n".join(lines))


diff_viewer_tool = ToolDefinition(
    name="diff_viewer",
    description="View differences between file versions with unified diff, inline diff, or stats. Supports comparing files, showing before/after, or comparing against current file on disk.",
    input_schema=obj_schema(
        {
            "files": prop(
                "array",
                "List of files to compare. Each entry: {path, before?, after?}. Use '__file__' to load from disk.",
                items=obj_schema(
                    {
                        "path": prop("string", "File path (for display)"),
                        "before": prop("string", "Original content (or '__file__' to load from disk)"),
                        "after": prop("string", "New content (or '__file__' to load from disk)"),
                    },
                    ["path"],
                ),
            ),
            "context_lines": prop("number", "Number of context lines around changes (default: 3)"),
            "format": prop("string", "Diff format (default: unified)", enum=["unified", "inline", "stat"]),
        },
        ["files"],
    ),
    validator=_validate,
    run=_run,
)
