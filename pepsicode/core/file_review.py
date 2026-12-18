from __future__ import annotations

from pathlib import Path

from pepsicode.execution.filesystem import FILES, build_unified_diff
from pepsicode.tooling import ToolContext, ToolResult, ToolStatus

__all__ = ["apply_reviewed_file_change", "build_unified_diff"]


def apply_reviewed_file_change(
    context: ToolContext,
    file_path: str,
    target_path: str | Path,
    next_content: str,
    *,
    expected_version: str | None = None,
) -> ToolResult:
    try:
        FILES.write_text(context, target_path, next_content, expected=expected_version)
    except PermissionError as error:
        return ToolResult(False, str(error), status=ToolStatus.BLOCKED)
    return ToolResult(ok=True, output=f"Applied reviewed changes to {file_path}")
