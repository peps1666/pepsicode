from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from pepsicode.execution import process as process_service
from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._output import truncate_output
from pepsicode.tools._schema import enum_opt, int_range, obj_schema, prop, req_str

_ERROR_RE = re.compile(r"(\w+Error|\w+Exception): (.+)", re.MULTILINE)
_PY_TB_RE = re.compile(r'File "([^"]+)", line (\d+), in (.+)', re.MULTILINE)
_NODE_STACK_RE = re.compile(r"at .+ \((.+):(\d+):(\d+)\)", re.MULTILINE)
_GENERIC_PATTERNS = (
    r"(?:error|ERROR|Error|fatal|FATAL|warning|WARNING)[:\s]+(.+)",
    r"failed to (.+)",
    r"cannot (.+)",
    r"invalid (.+)",
)


def _extract_error(output: str) -> tuple[str, str]:
    m = _ERROR_RE.search(output)
    return (m.group(1), m.group(2)) if m else ("UnknownError", output[:200])


def _parse_python_error(output: str, cwd: str) -> dict[str, Any]:
    error_type, error_message = _extract_error(output)
    errors: list[dict[str, Any]] = []
    for file_path, line_num, func_name in _PY_TB_RE.findall(output):
        abs_path = Path(file_path) if Path(file_path).is_absolute() else Path(cwd) / file_path
        context_lines: list[str] = []
        if abs_path.exists():
            try:
                lines = FILES.read_text(abs_path).split("\n")
                idx = int(line_num) - 1
                context_lines = [
                    f"{'→ ' if i == idx else '  '}{i + 1:4d} | {lines[i]}"
                    for i in range(max(0, idx - 2), min(len(lines), idx + 3))
                ]
            except Exception:
                context_lines = ["Unable to read file"]
        try:
            rel = str(abs_path.relative_to(cwd))
        except (ValueError, TypeError):
            rel = file_path
        errors.append({"file": rel, "line": int(line_num), "function": func_name, "context": "\n".join(context_lines)})
    if not errors and (line_match := re.search(r"line (\d+)", error_message)):
        errors.append({"file": "unknown", "line": int(line_match.group(1)), "function": "unknown", "context": ""})
    return {"type": error_type, "message": error_message, "frames": errors}


def _parse_node_error(output: str, cwd: str) -> dict[str, Any]:
    error_type, error_message = _extract_error(output)
    frames = [
        {"file": f, "line": int(ln), "column": int(col)}
        for f, ln, col in (m.groups() for m in _NODE_STACK_RE.finditer(output))
    ]
    return {"type": error_type, "message": error_message, "frames": frames[:5]}


def _parse_generic_error(output: str) -> dict[str, Any]:
    for pat in _GENERIC_PATTERNS:
        if m := re.search(pat, output, re.IGNORECASE):
            return {"type": "Error", "message": m.group(1) if m.lastindex else output[:200], "frames": []}
    return {"type": "Error", "message": output[:200], "frames": []}


def _validate(input_data: dict) -> dict:
    return {
        "command": req_str(input_data, "command", strip=True, msg="command is required and must be non-empty"),
        "cwd": input_data.get("cwd", "."),
        "timeout": int_range(input_data, "timeout", 1, 300, 30, suffix=" seconds"),
        "language": enum_opt(input_data, "language", ("auto", "python", "node", "generic"), "auto"),
    }


def _run(input_data: dict, context) -> ToolResult:
    command, timeout, language = input_data["command"], input_data["timeout"], input_data["language"]
    work_dir = FILES.checked_path(Path(context.cwd) / input_data["cwd"], "command_cwd")
    if not work_dir.exists():
        return ToolResult(ok=False, output=f"Working directory not found: {work_dir}")
    shell_cmd = ["cmd", "/d", "/s", "/c", command] if sys.platform == "win32" else ["/bin/sh", "-c", command]
    try:
        result = process_service.run(shell_cmd, cwd=str(work_dir), capture_output=True, text=True, timeout=timeout)
        success, stdout, stderr = result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return ToolResult(ok=False, output=f"❌ Command timed out after {timeout} seconds\n\nCommand: {command}")
    except FileNotFoundError:
        return ToolResult(ok=False, output=f"❌ Command not found\n\nCommand: {command}")
    except Exception as e:
        return ToolResult(ok=False, output=f"❌ Execution error: {e}\n\nCommand: {command}")
    error_output = stderr or stdout
    parsed_error = None
    if not success and error_output:
        if language == "python" or (language == "auto" and "python" in command.lower()):
            parsed_error = _parse_python_error(error_output, str(work_dir))
        elif language == "node" or (language == "auto" and "node" in command.lower()):
            parsed_error = _parse_node_error(error_output, str(work_dir))
        else:
            parsed_error = _parse_generic_error(error_output)
    if success:
        lines = ["✓ Command succeeded", ""]
        if stdout:
            lines.extend(
                ["Output:", truncate_output(stdout, 5000, "\n\n... (output truncated, showing first 5000 chars)")]
            )
    else:
        lines = ["❌ Command failed", f"Exit code: {result.returncode}", ""]
        if parsed_error:
            lines.extend(
                ["🔍 Error Analysis:", f"  Type: {parsed_error['type']}", f"  Message: {parsed_error['message']}", ""]
            )
            if parsed_error.get("frames"):
                lines.append("📜 Stack Trace:")
                for i, frame in enumerate(parsed_error["frames"][:3], 1):
                    lines.append(f"  {i}. {frame.get('file', 'unknown')}")
                    if "line" in frame:
                        lines.append(f"     Line: {frame['line']}")
                    if "function" in frame:
                        lines.append(f"     Function: {frame['function']}")
                    if frame.get("context"):
                        lines.extend(["     Context:", *(f"       {ln}" for ln in frame["context"].split("\n"))])
                    lines.append("")
            lines.extend(
                [
                    "",
                    "-" * 60,
                    "",
                    "Full Error Output:",
                    truncate_output(error_output, 3000, "\n\n... (error output truncated)"),
                ]
            )
        else:
            if stderr:
                lines.extend(["Error Output:", truncate_output(stderr, 3000)])
            if stdout:
                lines.extend(["Standard Output:", truncate_output(stdout, 3000)])
    return ToolResult(ok=success, output="\n".join(lines))


run_with_debug_tool = ToolDefinition(
    name="run_with_debug",
    description="Run a command and automatically parse error output. Supports Python tracebacks, Node.js stack traces, and generic errors. Returns structured error analysis with file locations and context.",
    input_schema=obj_schema(
        {
            "command": prop("string", "Command to execute"),
            "cwd": prop("string", "Working directory (default: current directory)"),
            "timeout": prop("number", "Timeout in seconds (default: 30, max: 300)"),
            "language": prop(
                "string", "Language for error parsing (default: auto)", enum=["auto", "python", "node", "generic"]
            ),
        },
        ["command"],
    ),
    validator=_validate,
    run=_run,
)
