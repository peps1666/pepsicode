from __future__ import annotations

import os
import re
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist-electron",
    "release",
    ".evals",
    ".eval-work",
}
MAX_FILES = 5000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 100_000


def _raise_walk_error(error: OSError) -> None:
    raise error


def _files(root: Path, context) -> Iterator[Path]:
    if root.is_file():
        yield root
        return
    for directory, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        current = Path(directory)
        eligible_dirs = []
        for name in sorted(dirnames):
            if name in SKIP_DIRS:
                continue
            candidate = current / name
            try:
                if FILES.checked_path(candidate, "search", context=context) == candidate:
                    eligible_dirs.append(name)
            except (OSError, RuntimeError):
                continue
        dirnames[:] = eligible_dirs
        for name in sorted(filenames):
            candidate = current / name
            if candidate.is_symlink():
                try:
                    target = FILES.checked_path(candidate, "search", context=context)
                    if target == candidate and target.is_file():
                        yield target
                except (OSError, RuntimeError):
                    continue
            else:
                yield candidate


def _validate(input_data: dict) -> dict:
    pattern = input_data.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern is required")
    return {
        "pattern": pattern,
        "path": input_data.get("path", "."),
    }


def _run(input_data: dict, context) -> ToolResult:
    root = FILES.checked_path(input_data["path"], "search", context=context)
    if not root.exists():
        return ToolResult(ok=False, output=f"Path does not exist: {input_data['path']}")
    try:
        regex = re.compile(input_data["pattern"])
    except re.error as error:
        return ToolResult(ok=False, output=f"Invalid regex pattern: {error}")

    results: list[str] = []
    skipped = 0
    output_chars = 0
    truncation = ""
    try:
        for index, path in enumerate(islice(_files(root, context), MAX_FILES + 1)):
            if index == MAX_FILES:
                truncation = f"Results truncated at {MAX_FILES} files."
                break
            try:
                snapshot = FILES.snapshot(
                    context, path, intent="search", observe=False, max_bytes=MAX_FILE_BYTES, compute_version=False
                )
                raw = snapshot.content
                if raw is None or b"\x00" in raw[:8192]:
                    skipped += 1
                    continue
                text = snapshot.text
            except (OSError, UnicodeDecodeError, RuntimeError):
                skipped += 1
                continue
            if not regex.search(text):
                continue
            lines = text.splitlines()
            try:
                relative = Path(os.path.relpath(path, context.cwd))
            except ValueError:
                relative = path  # Different Windows drives
            for number, line in enumerate(lines, start=1):
                if regex.search(line):
                    match = f"{relative.as_posix()}:{number}:{line}"
                    remaining = MAX_OUTPUT_CHARS - output_chars
                    results.append(match[:remaining])
                    output_chars += len(match) + 1
                    if output_chars >= MAX_OUTPUT_CHARS:
                        truncation = "Results truncated at the output limit."
                        break
            if truncation:
                break
    except PermissionError:
        return ToolResult(ok=False, output=f"Permission denied: {root}")
    except OSError as error:
        return ToolResult(ok=False, output=f"Cannot read directory: {error}")

    output = "\n".join(results) if results else "No matches found."
    if skipped:
        output += f"\n({skipped} file(s) skipped)"
    if truncation:
        output += f"\n\n[!] {truncation} Try a more specific path."
    return ToolResult(ok=True, output=output)


grep_files_tool = ToolDefinition(
    name="grep_files",
    description="Search one UTF-8 text file or recursively search a directory using a regex pattern.",
    input_schema={
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Directory or single file to search, default: workspace root."},
        },
        "required": ["pattern"],
    },
    validator=_validate,
    run=_run,
    affects_workspace=False,
    observation_trust="host_filesystem",
    concurrency_safe=True,
)
