from __future__ import annotations

import fnmatch
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import bool_opt, int_range, obj_schema, prop
from pepsicode.tools.grep_files import SKIP_DIRS

MAX_ENTRIES = 5000
IGNORE_DIRS = SKIP_DIRS | {"env"}
_FILE_ICONS = {
    ".py": "\U0001f40d",
    ".js": "\U0001f4dc",
    ".ts": "\U0001f4dc",
    ".jsx": "⚛️",
    ".tsx": "⚛️",
    ".html": "\U0001f310",
    ".css": "\U0001f3a8",
    ".md": "\U0001f4cb",
    ".json": "\U0001f4e6",
    ".yaml": "⚙️",
    ".yml": "⚙️",
    ".toml": "⚙️",
    ".txt": "\U0001f4c4",
    ".log": "\U0001f4dd",
    ".sh": "[sh]",
    ".bat": "[bat]",
    ".gitignore": "\U0001f512",
    ".env": "\U0001f512",
    ".lock": "\U0001f512",
    ".png": "[img]",
    ".jpg": "[img]",
    ".jpeg": "[img]",
    ".svg": "\U0001f5bc️",
    ".ipynb": "\U0001f4d3",
}


def _format_size(size_bytes: int) -> str:
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def _format_time(timestamp: float) -> str:
    diff = time.time() - timestamp
    if diff < 3600:
        return f"{int(diff / 60)}m ago"
    if diff < 86400:
        return f"{int(diff / 3600)}h ago"
    if diff < 604800:
        return f"{int(diff / 86400)}d ago"
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")


def _get_file_icon(file_path: Path) -> str:
    return "\U0001f4d6" if file_path.name == "README" else _FILE_ICONS.get(file_path.suffix.lower(), "\U0001f4c4")


def _get_file_status_color(timestamp: float) -> str:
    age = time.time() - timestamp
    return "\U0001f7e2" if age < 3600 else "\U0001f7e1" if age < 86400 else "[old]"


@dataclass
class _TreeStats:
    files: int = 0
    dirs: int = 0
    truncated: bool = False


def _tree_entries(path, context, stats: _TreeStats, show_hidden: bool):
    if stats.truncated:
        return
    path = FILES.checked_path(path, "list", context=context)
    for entry in path.iterdir():
        if not show_hidden and entry.name.startswith("."):
            continue
        try:
            if FILES.checked_path(entry, "list", context=context) != entry:
                continue
            info = entry.stat()
        except (OSError, RuntimeError):
            continue
        is_dir = stat.S_ISDIR(info.st_mode)
        if (is_dir and entry.name in IGNORE_DIRS) or not (is_dir or stat.S_ISREG(info.st_mode)):
            continue
        if stats.files + stats.dirs == MAX_ENTRIES:
            stats.truncated = True
            break
        if is_dir:
            stats.dirs += 1
        else:
            stats.files += 1
        yield is_dir, entry, info


def _build_tree(
    path: Path,
    *,
    context,
    stats: _TreeStats,
    max_depth: int,
    show_hidden: bool,
    deeper: list[Path],
    prefix: str = "",
    depth: int = 0,
) -> list[str]:
    lines: list[str] = []
    try:
        entries = sorted(
            _tree_entries(path, context, stats, show_hidden), key=lambda i: (not i[0], i[1].name.lower(), i[1].name)
        )
    except PermissionError:
        return [f"{prefix}\u2514\u2500\u2500 \U0001f512 Permission denied"]
    for index, (is_dir, entry, info) in enumerate(entries):
        is_last = index == len(entries) - 1
        connector, ext = ("\u2514\u2500\u2500 ", "    ") if is_last else ("\u251c\u2500\u2500 ", "\u2502   ")
        if is_dir:
            lines.append(f"{prefix}{connector}\U0001f4c1 {entry.name}")
            if depth == max_depth:
                lines.append(f"{prefix}{ext}    ...")
                deeper.append(entry)
            else:
                lines.extend(
                    _build_tree(
                        entry,
                        context=context,
                        stats=stats,
                        max_depth=max_depth,
                        show_hidden=show_hidden,
                        deeper=deeper,
                        prefix=prefix + ext,
                        depth=depth + 1,
                    )
                )
        else:
            lines.append(
                f"{prefix}{connector}{_get_file_status_color(info.st_mtime)} {_get_file_icon(entry)} "
                f"{entry.name} ({_format_size(info.st_size)}, {_format_time(info.st_mtime)})"
            )
    return lines


def _validate(input_data: dict) -> dict:
    return {
        "path": input_data.get("path", "."),
        "max_depth": int_range(input_data, "max_depth", 1, 10, 3),
        "show_hidden": bool_opt(input_data, "show_hidden"),
        "pattern": input_data.get("pattern"),
    }


def _run(input_data: dict, context) -> ToolResult:
    target = FILES.checked_path(Path(context.cwd) / input_data["path"], "list", context=context)
    max_depth, show_hidden, pattern = input_data["max_depth"], input_data["show_hidden"], input_data.get("pattern")
    if not target.exists():
        return ToolResult(ok=False, output=f"Path not found: {target}")
    stats, deeper = _TreeStats(), []
    tree_lines = (
        _build_tree(target, context=context, stats=stats, max_depth=max_depth, show_hidden=show_hidden, deeper=deeper)
        if target.is_dir()
        else []
    )
    while deeper and not stats.truncated:
        try:
            deeper.extend(e for is_dir, e, _ in _tree_entries(deeper.pop(), context, stats, show_hidden) if is_dir)
        except OSError:
            continue
    if pattern:
        tree_lines = [line for line in tree_lines if fnmatch.fnmatch(line, f"*{pattern}*")]
        if not tree_lines:
            return ToolResult(ok=True, output=f"No files match pattern '{pattern}'")
    body = [f"\U0001f4c1 {target.name}", *(f"  {line}" for line in tree_lines)] if target.is_dir() else tree_lines
    lines = [
        f"\U0001f333 File Tree: {input_data['path']}",
        "=" * 60,
        "",
        *body,
        "",
        "-" * 60,
        "\U0001f4ca Stats:",
        f"  Files: {stats.files}",
        f"  Directories: {stats.dirs}",
        f"  Max depth shown: {max_depth}",
        *([f"  [!] Tree truncated at {MAX_ENTRIES} entries."] if stats.truncated else []),
        "",
        "\U0001f3a8 Legend:",
        "  \U0001f7e2 Modified < 1h ago",
        "  \U0001f7e1 Modified < 24h ago",
        "  ⚫ Modified > 24h ago",
    ]
    return ToolResult(ok=True, output="\n".join(lines))


file_tree_tool = ToolDefinition(
    name="file_tree",
    description="Display a visual file tree with file sizes, modification times, and type icons. Supports filtering by pattern and controlling depth.",
    input_schema=obj_schema(
        {
            "path": prop("string", "Directory or file path to display (default: current directory)"),
            "max_depth": prop("number", "Maximum depth to display (default: 3, max: 10)"),
            "show_hidden": prop("boolean", "Show hidden files (starting with .) (default: false)"),
            "pattern": prop("string", "Filter files by glob pattern (e.g., '*.py', 'test_*')"),
        }
    ),
    validator=_validate,
    run=_run,
    concurrency_safe=True,
)
