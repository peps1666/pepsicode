from __future__ import annotations

import os
import re
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str


def _words(s: str) -> set[str]:
    return set(s.split())


SKIP_DIRS = _words(
    ".git node_modules __pycache__ .venv venv .tox dist build .pytest_cache .mypy_cache .ruff_cache "
    "dist-electron release .evals .eval-work"
)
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
        eligible: list[str] = []
        for name in sorted(dirnames):
            if name in SKIP_DIRS:
                continue
            cand = current / name
            try:
                if FILES.checked_path(cand, "search", context=context) == cand:
                    eligible.append(name)
            except (OSError, RuntimeError):
                continue
        dirnames[:] = eligible
        for name in sorted(filenames):
            cand = current / name
            if not cand.is_symlink():
                yield cand
            else:
                try:
                    target = FILES.checked_path(cand, "search", context=context)
                    if target == cand and target.is_file():
                        yield target
                except (OSError, RuntimeError):
                    continue


def _validate(input_data: dict) -> dict:
    return {"pattern": req_str(input_data, "pattern"), "path": input_data.get("path", ".")}


def _run(input_data: dict, context) -> ToolResult:
    root = FILES.checked_path(input_data["path"], "search", context=context)
    if not root.exists():
        return ToolResult(ok=False, output=f"Path does not exist: {input_data['path']}")
    try:
        regex = re.compile(input_data["pattern"])
    except re.error as error:
        return ToolResult(ok=False, output=f"Invalid regex pattern: {error}")
    results: list[str] = []
    skipped = output_chars = 0
    truncation = ""
    try:
        for index, path in enumerate(islice(_files(root, context), MAX_FILES + 1)):
            if index == MAX_FILES:
                truncation = f"Results truncated at {MAX_FILES} files."
                break
            try:
                snap = FILES.snapshot(
                    context, path, intent="search", observe=False, max_bytes=MAX_FILE_BYTES, compute_version=False
                )
                if snap.content is None or b"\x00" in snap.content[:8192]:
                    skipped += 1
                    continue
                text = snap.text
            except (OSError, UnicodeDecodeError, RuntimeError):
                skipped += 1
                continue
            if not regex.search(text):
                continue
            try:
                relative = Path(os.path.relpath(path, context.cwd))
            except ValueError:
                relative = path
            for number, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    match = f"{relative.as_posix()}:{number}:{line}"
                    results.append(match[: MAX_OUTPUT_CHARS - output_chars])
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
    input_schema=obj_schema(
        {
            "pattern": prop("string"),
            "path": prop("string", "Directory or single file to search, default: workspace root."),
        },
        ["pattern"],
    ),
    validator=_validate,
    run=_run,
    affects_workspace=False,
    observation_trust="host_filesystem",
    concurrency_safe=True,
)
