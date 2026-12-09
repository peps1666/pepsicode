from __future__ import annotations

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.workspace import resolve_tool_path

DEFAULT_READ_LIMIT = 8000
MAX_READ_LIMIT = 20000


def _validate(input_data: dict) -> dict:
    path = input_data.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    offset = int(input_data.get("offset", 0))
    limit = int(input_data.get("limit", DEFAULT_READ_LIMIT))
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if limit < 1 or limit > MAX_READ_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_READ_LIMIT}")
    start_line = input_data.get("start_line")
    end_line = input_data.get("end_line")
    for name, value in (("start_line", start_line), ("end_line", end_line)):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{name} must be an integer >= 1")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line must be >= start_line")
    return {"path": path, "offset": offset, "limit": limit, "start_line": start_line, "end_line": end_line}


def _run(input_data: dict, context) -> ToolResult:
    target = resolve_tool_path(context, input_data["path"], "read")

    try:
        # Read using the cache
        snapshot = FILES.snapshot(context, target)
        if snapshot.content is None:
            raise FileNotFoundError(str(target))
        content = snapshot.text
    except UnicodeDecodeError:
        return ToolResult(
            ok=False,
            output=f"File {input_data['path']} appears to be binary. Cannot read as text.",
        )

    offset = input_data["offset"]
    limit = input_data["limit"]
    requested_end = len(content)
    total_lines = content.count("\n") + bool(content and not content.endswith("\n"))
    start_line, end_line = input_data.get("start_line"), input_data.get("end_line")
    if start_line is not None or end_line is not None:
        lines = content.split("\n")
        first = (start_line or 1) - 1
        if first >= total_lines:
            offset = len(content)
        else:
            offset = sum(len(line) + 1 for line in lines[:first])
        last = min(end_line or total_lines, total_lines)
        if last < total_lines:
            requested_end = offset + sum(len(line) + 1 for line in lines[first:last])
    end = min(requested_end, offset + limit)
    if end < requested_end:
        newline = content.rfind("\n", offset, end)
        if newline >= offset:
            end = newline + 1
    chunk = content[offset:end]
    first_line = content.count("\n", 0, offset) + 1 if chunk else 0
    last_line = first_line + chunk.count("\n") - chunk.endswith("\n")
    truncated = end < requested_end
    header = "\n".join(
        [
            f"FILE: {input_data['path']}",
            f"OFFSET: {offset}",
            f"END: {end}",
            f"TOTAL_CHARS: {len(content)}",
            f"LINES: {first_line}-{last_line} of {total_lines}",
            f"TRUNCATED: {'yes - call read_file again with offset ' + str(end) if truncated else 'no'}",
            "",
        ]
    )
    return ToolResult(ok=True, output=header + chunk)


read_file_tool = ToolDefinition(
    name="read_file",
    description="Read a UTF-8 text file relative to the workspace root by character offset or 1-based line range.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "0-based character offset, default 0."},
            "limit": {
                "type": "integer",
                "description": f"Maximum characters to read, default {DEFAULT_READ_LIMIT}, max {MAX_READ_LIMIT}.",
            },
            "start_line": {"type": "integer", "minimum": 1, "description": "First line to read, inclusive, default 1."},
            "end_line": {"type": "integer", "minimum": 1, "description": "Last line to read, inclusive, default EOF."},
        },
        "required": ["path"],
    },
    validator=_validate,
    run=_run,
    affects_workspace=False,
    observation_trust="host_filesystem",
    concurrency_safe=True,
)
