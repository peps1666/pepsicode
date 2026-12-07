from __future__ import annotations

import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools.grep_files import SKIP_DIRS

# ---------------------------------------------------------------------------
# File Tree Helpers
# ---------------------------------------------------------------------------


def _format_size(size_bytes: int) -> str:
    """Format file size in human-readable format."""
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def _format_time(timestamp: float) -> str:
    """Format timestamp in human-readable format."""
    dt = datetime.fromtimestamp(timestamp)
    now = time.time()
    diff = now - timestamp

    if diff < 3600:
        mins = int(diff / 60)
        return f"{mins}m ago"
    elif diff < 86400:
        hours = int(diff / 3600)
        return f"{hours}h ago"
    elif diff < 604800:
        days = int(diff / 86400)
        return f"{days}d ago"
    else:
        return dt.strftime("%Y-%m-%d")


def _get_file_icon(file_path: Path) -> str:
    """Get icon based on file extension."""
    ext = file_path.suffix.lower()
    icons = {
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
    if file_path.name == "README":
        return "\U0001f4d6"
    return icons.get(ext, "\U0001f4c4")


def _get_file_status_color(timestamp: float) -> str:
    """Get status indicator based on file modification time."""
    age = time.time() - timestamp
    if age < 3600:
        return "\U0001f7e2"
    if age < 86400:
        return "\U0001f7e1"
    return "[old]"


MAX_ENTRIES = 5000
IGNORE_DIRS = SKIP_DIRS | {"env"}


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
                continue  # Skip symlinks and junctions.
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
    """Render visible directories and queue deeper ones for statistics."""
    lines: list[str] = []
    try:
        entries = sorted(
            _tree_entries(path, context, stats, show_hidden),
            key=lambda item: (not item[0], item[1].name.lower(), item[1].name),
        )
    except PermissionError:
        return [f"{prefix}\u2514\u2500\u2500 \U0001f512 Permission denied"]
    for index, (is_dir, entry, info) in enumerate(entries):
        is_last = index == len(entries) - 1
        connector = "\u2514\u2500\u2500 " if is_last else "\u251c\u2500\u2500 "
        extension = "    " if is_last else "\u2502   "
        if is_dir:
            lines.append(f"{prefix}{connector}\U0001f4c1 {entry.name}")
            if depth == max_depth:
                lines.append(f"{prefix}{extension}    ...")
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
                        prefix=prefix + extension,
                        depth=depth + 1,
                    )
                )
        else:
            status = _get_file_status_color(info.st_mtime)
            icon = _get_file_icon(entry)
            size = _format_size(info.st_size)
            mod_time = _format_time(info.st_mtime)
            lines.append(f"{prefix}{connector}{status} {icon} {entry.name} ({size}, {mod_time})")
    return lines


# ---------------------------------------------------------------------------
# Tool Implementation
# ---------------------------------------------------------------------------


def _validate(input_data: dict) -> dict:
    path = input_data.get("path", ".")
    max_depth = int(input_data.get("max_depth", 3))
    if max_depth < 1 or max_depth > 10:
        raise ValueError("max_depth must be between 1 and 10")
    show_hidden = input_data.get("show_hidden", False)
    if not isinstance(show_hidden, bool):
        raise ValueError("show_hidden must be a boolean")

    pattern = input_data.get("pattern")

    return {
        "path": path,
        "max_depth": max_depth,
        "show_hidden": show_hidden,
        "pattern": pattern,
    }


def _run(input_data: dict, context) -> ToolResult:
    """Display file tree."""
    target = FILES.checked_path(Path(context.cwd) / input_data["path"], "list", context=context)
    max_depth = input_data["max_depth"]
    show_hidden = input_data["show_hidden"]
    pattern = input_data.get("pattern")

    if not target.exists():
        return ToolResult(ok=False, output=f"Path not found: {target}")

    stats = _TreeStats()
    deeper: list[Path] = []
    tree_lines = (
        _build_tree(target, context=context, stats=stats, max_depth=max_depth, show_hidden=show_hidden, deeper=deeper)
        if target.is_dir()
        else []
    )

    while deeper and not stats.truncated:
        try:
            deeper.extend(
                entry for is_dir, entry, _ in _tree_entries(deeper.pop(), context, stats, show_hidden) if is_dir
            )
        except OSError:
            continue

    # Apply pattern filter if provided
    if pattern:
        import fnmatch

        tree_lines = [line for line in tree_lines if fnmatch.fnmatch(line, f"*{pattern}*")]
        if not tree_lines:
            return ToolResult(
                ok=True,
                output=f"No files match pattern '{pattern}'",
            )

    # Format output
    lines = [
        f"\U0001f333 File Tree: {input_data['path']}",
        "=" * 60,
        "",
    ]

    # Add target name at root
    if target.is_dir():
        lines.append(f"\U0001f4c1 {target.name}")
        for line in tree_lines:
            lines.append(f"  {line}")
    else:
        for line in tree_lines:
            lines.append(line)

    lines.extend(
        [
            "",
            "-" * 60,
            "\U0001f4ca Stats:",
            f"  Files: {stats.files}",
            f"  Directories: {stats.dirs}",
            f"  Max depth shown: {max_depth}",
        ]
    )

    if stats.truncated:
        lines.append(f"  [!] Tree truncated at {MAX_ENTRIES} entries.")

    # Legend
    lines.extend(
        [
            "",
            "\U0001f3a8 Legend:",
            "  \U0001f7e2 Modified < 1h ago",
            "  \U0001f7e1 Modified < 24h ago",
            "  ⚫ Modified > 24h ago",
        ]
    )

    return ToolResult(ok=True, output="\n".join(lines))


file_tree_tool = ToolDefinition(
    name="file_tree",
    description="Display a visual file tree with file sizes, modification times, and type icons. Supports filtering by pattern and controlling depth.",
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Directory or file path to display (default: current directory)"},
            "max_depth": {"type": "number", "description": "Maximum depth to display (default: 3, max: 10)"},
            "show_hidden": {"type": "boolean", "description": "Show hidden files (starting with .) (default: false)"},
            "pattern": {"type": "string", "description": "Filter files by glob pattern (e.g., '*.py', 'test_*')"},
        },
    },
    validator=_validate,
    run=_run,
    concurrency_safe=True,
)
