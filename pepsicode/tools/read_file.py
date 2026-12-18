from __future__ import annotations

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import int_range, obj_schema, prop, req_str
from pepsicode.workspace import resolve_tool_path

DEFAULT_READ_LIMIT = 8000
MAX_READ_LIMIT = 20000


def _validate(input_data: dict) -> dict:
    path = req_str(input_data, "path")
    offset = int(input_data.get("offset", 0))
    if offset < 0:
        raise ValueError("offset must be >= 0")
    limit = int_range(input_data, "limit", 1, MAX_READ_LIMIT, DEFAULT_READ_LIMIT)
    start_line, end_line = input_data.get("start_line"), input_data.get("end_line")
    for name, value in (("start_line", start_line), ("end_line", end_line)):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{name} must be an integer >= 1")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line must be >= start_line")
    return {"path": path, "offset": offset, "limit": limit, "start_line": start_line, "end_line": end_line}


def _run(input_data: dict, context) -> ToolResult:
    target = resolve_tool_path(context, input_data["path"], "read")
    try:
        snapshot = FILES.snapshot(context, target)
        if snapshot.content is None:
            raise FileNotFoundError(str(target))
        content = snapshot.text
    except UnicodeDecodeError:
        return ToolResult(ok=False, output=f"File {input_data['path']} appears to be binary. Cannot read as text.")
    offset, limit, requested_end = input_data["offset"], input_data["limit"], len(content)
    total_lines = content.count("\n") + bool(content and not content.endswith("\n"))
    start_line, end_line = input_data.get("start_line"), input_data.get("end_line")
    if start_line is not None or end_line is not None:
        lines = content.split("\n")
        first = (start_line or 1) - 1
        offset = len(content) if first >= total_lines else sum(len(line) + 1 for line in lines[:first])
        last = min(end_line or total_lines, total_lines)
        if last < total_lines:
            requested_end = offset + sum(len(line) + 1 for line in lines[first:last])
    end = min(requested_end, offset + limit)
    if end < requested_end and (nl := content.rfind("\n", offset, end)) >= offset:
        end = nl + 1
    chunk = content[offset:end]
    first_line = content.count("\n", 0, offset) + 1 if chunk else 0
    last_line = first_line + chunk.count("\n") - chunk.endswith("\n")
    trunc = f"yes - call read_file again with offset {end}" if end < requested_end else "no"
    header = (
        f"FILE: {input_data['path']}\nOFFSET: {offset}\nEND: {end}\nTOTAL_CHARS: {len(content)}\n"
        f"LINES: {first_line}-{last_line} of {total_lines}\nTRUNCATED: {trunc}\n"
    )
    return ToolResult(ok=True, output=header + chunk)


read_file_tool = ToolDefinition(
    name="read_file",
    description="Read a UTF-8 text file relative to the workspace root by character offset or 1-based line range.",
    input_schema=obj_schema(
        {
            "path": prop("string"),
            "offset": prop("integer", "0-based character offset, default 0."),
            "limit": prop(
                "integer", f"Maximum characters to read, default {DEFAULT_READ_LIMIT}, max {MAX_READ_LIMIT}."
            ),
            "start_line": prop("integer", "First line to read, inclusive, default 1.", minimum=1),
            "end_line": prop("integer", "Last line to read, inclusive, default EOF.", minimum=1),
        },
        ["path"],
    ),
    validator=_validate,
    run=_run,
    affects_workspace=False,
    observation_trust="host_filesystem",
    concurrency_safe=True,
)
