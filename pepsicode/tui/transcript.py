from __future__ import annotations

from pepsicode.agents.status import SUBAGENT_TOOLS
from pepsicode.llm.assistant_text import parse_assistant_text

from .chrome import (
    ACCENT,
    BOLD,
    BORDER,
    BRAND_LIME,
    BRIGHT_RED,
    CYAN,
    DIFF_ADD_BG,
    DIFF_DEL_BG,
    DIM,
    GREEN,
    ICON_DIVIDER,
    ICON_DOT,
    RED,
    RESET,
    SUBTLE,
    USER_BG,
    YELLOW,
    _cached_terminal_size,
    char_display_width,
    paint_row,
    string_display_width,
    strip_ansi,
    style_diff_lines,
    truncate_plain,
    wrap_text,
)
from .markdown import render_markdownish
from .types import TranscriptEntry

# Pre-build the separator — Claude-style simple thin line
_SEPARATOR = f"  {SUBTLE}{ICON_DIVIDER * 12}{RESET}"
_SEPARATOR_LINES = ["", _SEPARATOR, ""]
_SEPARATOR_LINE_COUNT = 3


def _indent_block(text: str, prefix: str = "  ") -> str:
    """Indent all lines in a block of text."""
    return "\n".join(prefix + line for line in text.split("\n"))


def preview_tool_body(tool_name: str, body: str) -> str:
    """Truncate tool output based on tool name and content size."""
    max_chars = 1000 if tool_name == "read_file" else 1800
    max_lines = 20 if tool_name == "read_file" else 36

    lines = body.split("\n")
    limited_lines = lines[:max_lines] if len(lines) > max_lines else lines
    limited = "\n".join(limited_lines)

    if len(limited) > max_chars:
        limited = limited[:max_chars] + "..."

    if limited != body:
        return f"{limited}\n{DIM}... output truncated in transcript{RESET}"

    return limited


_TOOL_LABELS = {
    "read_file": "Read file",
    "write_file": "Write file",
    "edit_file": "Edit file",
    "patch_file": "Patch file",
    "run_command": "Run command",
    "search_files": "Search files",
    "grep_files": "Search files",
    "list_files": "List files",
    "file_tree": "Explore files",
    "web_fetch": "Fetch page",
    "task": "Run agent",
    "task_dispatch": "Dispatch agent",
    "task_retry": "Retry agent",
    "task_cancel": "Stop agent",
    "task_note": "Add agent context",
    "task_integrate": "Integrate agent changes",
    "task_deliver": "Deliver task result",
    "agent_status": "View agent status",
    "agent_report": "Report agent progress",
    "load_skill": "Load skill",
}


_DIFF_TOOLS = frozenset({"edit_file", "patch_file", "write_file", "diff_viewer"})
_PATH_TOOLS = frozenset({"read_file", "write_file", "edit_file", "patch_file", "list_files", "file_tree"})


def _tool_status(entry: TranscriptEntry) -> tuple[str, str, str]:
    """Return the ``(color, icon, label)`` used by the header."""
    if entry.status == "running":
        return YELLOW, "◌", "running"
    if entry.status == "error":
        return BRIGHT_RED, "✖", "failed"
    if entry.status == "success":
        return BRAND_LIME, "✓", "done"
    return SUBTLE, "·", ""


def _tool_summary(entry: TranscriptEntry, name: str) -> str:
    """Turn the raw input summary into a compact header target."""
    summary = entry.toolSummary or (entry.body if entry.status == "running" else "")
    summary = " ".join(strip_ansi(summary).split())
    if summary == name:
        return ""
    if summary.startswith(name + " "):
        summary = summary[len(name) + 1 :]
    return summary.removeprefix("path=").strip()


def _truncate_target(name: str, target: str, width: int) -> str:
    """Keep both the beginning and filename of a long path visible."""
    if name not in _PATH_TOOLS or string_display_width(target) <= width:
        return truncate_plain(target, width)
    # Structured input summaries may add these fields after a path. Keep them
    # when possible, while reserving room for the actual filename.
    path, extras = target, ""
    for marker in (" offset=", " limit=", " replacements="):
        if marker in path:
            path, tail = path.split(marker, 1)
            extras = marker + tail
            break
    separator = max(path.rfind("/"), path.rfind("\\"))
    if separator < 0:
        return truncate_plain(target, width)
    filename = path[separator + 1 :]
    if not filename:
        return truncate_plain(target, width)
    suffix = filename + extras
    if string_display_width(suffix) > width - 2:
        suffix = filename
    suffix_width = string_display_width(suffix)
    if suffix_width > width - 2:
        return truncate_plain(filename, width)
    prefix_budget = width - suffix_width - 2  # ellipsis and path separator
    used = 0
    prefix_end = 0
    for char in path[:separator]:
        used += char_display_width(char)
        if used > prefix_budget:
            break
        prefix_end += 1
    return f"{path[:prefix_end]}…{path[separator]}{suffix}"


def _render_tool_header(
    name: str,
    label: str,
    summary: str,
    cols: int,
    color: str,
    icon: str,
    status: str,
) -> str:
    """Build a one-line header with an optional trailing status.

    The last terminal column is left unused, matching FrameRenderer, so a
    full-width row cannot wrap. Narrow terminals drop the status before they
    truncate the operation itself.
    """
    available = max(1, cols - 1)
    right = f"{color}{status}{RESET}" if status else ""
    right_width = string_display_width(right)
    if right and available - right_width - 2 < 12:
        right, right_width = "", 0
    lead = f"{icon} {label}"
    lead_width = string_display_width(lead)
    # On narrow screens, showing what ran is more useful than showing "done".
    # Drop the status only when doing so actually makes room for the target.
    target_with_status = available - right_width - 2 - 2 - lead_width - 2
    target_without_status = available - 2 - lead_width - 2
    if right and summary and target_with_status < 4 <= target_without_status:
        right, right_width = "", 0
    left_budget = available - right_width - (2 if right else 0)
    lead_budget = max(1, left_budget - 2)
    if lead_width > lead_budget:
        lead = truncate_plain(lead, lead_budget)
        left = f"  {color}{lead}{RESET}"
    else:
        left = f"  {color}{icon}{RESET} {BOLD}{label}{RESET}"
        target_budget = lead_budget - string_display_width(lead) - 2
        if summary and target_budget >= 4:
            target = summary
            if name == "run_command" and not target.startswith("$"):
                target = f"$ {target}"
            target = _truncate_target(name, target, target_budget)
            style = ACCENT if name == "run_command" else CYAN if name in _PATH_TOOLS else SUBTLE
            left += f"  {style}{target}{RESET}"
    if string_display_width(left) > left_budget:
        left = truncate_plain(left, left_budget)
    if not right:
        return left
    # Keep status close enough to read as part of the row; on wide terminals a
    # far-right status would float away from short tool names.
    gap = min(4, max(2, available - string_display_width(left) - right_width))
    return f"{left}{' ' * gap}{right}"


def _output_style(name: str, line: str) -> tuple[str, str]:
    """Return ``(fg_style, bg_style)`` semantic colors without guessing at arbitrary output."""
    stripped = line.lstrip()
    if stripped.startswith(("ERROR:", "Error:", "error:")):
        return BRIGHT_RED, ""
    if name in _DIFF_TOOLS:
        if stripped.startswith(("+++", "---", "@@")):
            return CYAN, ""
        if stripped.startswith("+"):
            return GREEN, DIFF_ADD_BG
        if stripped.startswith("-"):
            return RED, DIFF_DEL_BG
    return "", ""


def _looks_like_diff_lines(lines: list[str]) -> bool:
    has_header = any(line.startswith(("--- ", "+++ ", "@@ ")) for line in lines)
    has_hunk = any(line.startswith(("+", "-")) and not line.startswith(("+++", "---")) for line in lines)
    return has_header and has_hunk


def render_tool_activity(entry: TranscriptEntry, cols: int, *, agent_hint: bool = False) -> list[str]:
    """Render a tool call as a compact header plus a left-railed output well."""
    cols = max(8, cols)
    name = entry.toolName or "tool"
    label = _TOOL_LABELS.get(name, name)
    running = entry.status == "running"
    failed = entry.status == "error"
    color, icon, status = _tool_status(entry)
    summary = _tool_summary(entry, name)
    hint = "  · 点击侧边查看" if agent_hint and name in SUBAGENT_TOOLS and cols >= 60 else ""
    header = _render_tool_header(name, label, summary, cols - string_display_width(hint), color, icon, status)
    if hint:
        header += f"{SUBTLE}{hint}{RESET}"

    # Two spaces, one rail cell, one gutter, and one unused terminal column.
    content_width = max(1, cols - 5)
    rail = BRIGHT_RED if failed else BORDER

    def row(prefix: str, text: str, style: str = "", bg: str = "", *, prestyled: bool = False) -> str:
        if prestyled:
            text = truncate_plain(text, content_width)
        else:
            text = truncate_plain(strip_ansi(text).expandtabs(4), content_width)
        if not strip_ansi(text):
            return f"  {rail}{prefix}{RESET}"
        styled = text if prestyled else (f"{style}{text}{RESET}" if style else text)
        if bg:
            styled = paint_row(styled, content_width, bg)
        return f"  {rail}{prefix}{RESET} {styled}"

    def body_row(text: str, style: str = "", bg: str = "", *, prestyled: bool = False) -> str:
        return row("│", text, style, bg, prestyled=prestyled)

    def close_row(text: str, style: str = SUBTLE) -> str:
        return row("╰", text, style)

    if running:
        return [header]

    # Shell output is the primary content of a command card. Other tools keep
    # their existing collapsed summaries, while failures always show details.
    if entry.collapsed and not failed and (name != "run_command" or not entry.toolSummary):
        body = " ".join(strip_ansi(entry.collapsedSummary or "").split()) or "No output"
        return [header, close_row(body)]

    if entry.collapsePhase and not entry.collapsed and not failed:
        return [header, close_row(f"collapsing{'.' * entry.collapsePhase}")]

    # Drop leading/trailing blank rows so the well starts and ends on content.
    raw_lines = (entry.body or "").splitlines()
    while raw_lines and not raw_lines[0].strip():
        raw_lines.pop(0)
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return [header, close_row("No output")]

    # Bound physical rows, including a single very long line on a narrow screen.
    max_rows = 8 if failed else 6
    clean_lines = [strip_ansi(raw).expandtabs(4) for raw in raw_lines]
    is_diff = name in _DIFF_TOOLS or _looks_like_diff_lines(clean_lines)
    output: list[tuple[str, str, str, bool]] = []
    truncated = False

    if is_diff:
        for styled_line, bg in style_diff_lines(clean_lines):
            parts = wrap_text(styled_line, content_width).split("\n")
            for part in parts:
                if len(output) >= max_rows:
                    truncated = True
                    break
                output.append((part, "", bg, True))
            if truncated:
                break
    else:
        for raw in clean_lines:
            style, bg = _output_style(name, raw)
            parts = wrap_text(raw, content_width).split("\n")
            for part in parts:
                if len(output) >= max_rows:
                    truncated = True
                    break
                output.append((part, style, bg, False))
            if truncated:
                break

    lines = [header]
    lines.extend(body_row(part, style or SUBTLE, bg, prestyled=prestyled) for part, style, bg, prestyled in output)
    if truncated:
        hint = "… output continues · /transcript-save <path>" if content_width > 3 else "…"
        lines.append(close_row(hint))
    return lines


def _render_user_card(body: str, width: int, body_width: int, *, indent: str = "") -> list[str]:
    """Render the accent stripe and background shared by both transcript views."""
    stripe = f"{indent}{BRAND_LIME}▎{RESET}"
    edge = paint_row(stripe, width, USER_BG)
    rows = [edge]
    for raw in (body or "").splitlines() or [""]:
        for part in wrap_text(raw, body_width).split("\n"):
            rows.append(paint_row(f"{stripe}  {part}", width, USER_BG) if part else edge)
    rows.append(edge)
    return rows


def _render_user_entry(entry: TranscriptEntry) -> str:
    cols, _ = _cached_terminal_size()
    # The panel indents two more columns and pads to its inner width.
    width = max(8, cols - 6)
    return "\n".join(_render_user_card(entry.body, width, max(2, width - 6), indent="  "))


def _render_transcript_entry(entry: TranscriptEntry) -> str:
    """Claude-style: minimal icons, clean labels."""
    if entry.kind == "user":
        return _render_user_entry(entry)

    if entry.kind == "assistant":
        if entry.status == "error":
            return f"{BRIGHT_RED}{BOLD}Error{RESET}\n{_indent_block(render_markdownish(entry.body))}"
        content, _ = parse_assistant_text(entry.body)
        return render_markdownish(content)

    if entry.kind == "progress":
        label = f"{ACCENT}{ICON_DOT}{RESET} {SUBTLE}progress{RESET}"
        content, _ = parse_assistant_text(entry.body)
        return f"{label}\n{_indent_block(render_markdownish(content))}"

    if entry.kind == "thinking":
        return f"{ACCENT}✻{RESET} {SUBTLE}thinking{RESET}\n{_indent_block(f'{SUBTLE}{entry.body}{RESET}')}"

    if entry.kind == "tool":
        cols, _ = _cached_terminal_size()
        return "\n".join(render_tool_activity(entry, max(8, cols - 4)))

    return ""


def get_transcript_window_size(window_size: int | None = None) -> int:
    """Calculate the number of lines to display in the transcript window."""
    if window_size is not None:
        return max(1, window_size)
    _, rows = _cached_terminal_size()
    return max(1, rows - 15)


# ---------------------------------------------------------------------------
# Per-entry rendering cache
# ---------------------------------------------------------------------------

_entry_cache: dict[int, tuple[tuple, list[str]]] = {}
_CACHE_MAX_SIZE = 500


def _remember_entry(cache: dict, entry_id: int, value: tuple, limit: int) -> None:
    if entry_id not in cache and len(cache) >= limit:
        # Evict in batches to keep long sequential traversals inexpensive.
        for key in list(cache)[: limit // 2]:
            del cache[key]
    cache[entry_id] = value


def _get_entry_lines(entry: TranscriptEntry) -> list[str]:
    state = (
        entry.kind,
        entry.body,
        entry.status,
        entry.collapsed,
        entry.collapsePhase,
        entry.collapsedSummary,
        entry.toolName,
        entry.toolSummary,
        _cached_terminal_size()[0] if entry.kind in ("tool", "user") else None,
    )

    entry_id = id(entry)
    cached = _entry_cache.get(entry_id)
    if cached is not None and cached[0] == state:
        return cached[1]

    lines = _render_transcript_entry(entry).split("\n")

    _remember_entry(_entry_cache, entry_id, (state, lines), _CACHE_MAX_SIZE)
    return lines


# ---------------------------------------------------------------------------
# Per-entry line count cache
# ---------------------------------------------------------------------------

_line_count_cache: dict[int, tuple[tuple, int]] = {}
# Counts are cheap compared with full rendered rows. Keep enough to measure
# long sessions without evicting every count during a sequential traversal.
_LINE_COUNT_CACHE_MAX_SIZE = 8192


def _get_entry_line_count(entry: TranscriptEntry) -> int:
    """Get the number of rendered lines for an entry (uses cache)."""
    state = (
        entry.kind,
        entry.body,
        entry.status,
        entry.collapsed,
        entry.collapsePhase,
        entry.collapsedSummary,
        entry.toolName,
        entry.toolSummary,
        _cached_terminal_size()[0] if entry.kind in ("tool", "user") else None,
    )
    entry_id = id(entry)

    cached_lc = _line_count_cache.get(entry_id)
    if cached_lc is not None and cached_lc[0] == state:
        return cached_lc[1]

    count = len(_get_entry_lines(entry))
    _remember_entry(_line_count_cache, entry_id, (state, count), _LINE_COUNT_CACHE_MAX_SIZE)
    return count


# ---------------------------------------------------------------------------
# Windowed transcript rendering
# ---------------------------------------------------------------------------


def _compute_total_lines(entries: list[TranscriptEntry]) -> int:
    """Compute total line count across all entries including separators."""
    if not entries:
        return 0
    total = 0
    for i, entry in enumerate(entries):
        if i > 0:
            total += _SEPARATOR_LINE_COUNT
        total += _get_entry_line_count(entry)
    return total


def _render_visible_window(
    entries: list[TranscriptEntry],
    start_line: int,
    end_line: int,
) -> list[str]:
    """Only render entries that intersect with the visible [start_line, end_line) range."""
    if not entries:
        return []

    result: list[str] = []
    current_line = 0

    for i, entry in enumerate(entries):
        if i > 0:
            sep_start = current_line
            sep_end = current_line + _SEPARATOR_LINE_COUNT
            if sep_start < end_line and sep_end > start_line:
                vis_start = max(0, start_line - sep_start)
                vis_end = min(_SEPARATOR_LINE_COUNT, end_line - sep_start)
                result.extend(_SEPARATOR_LINES[vis_start:vis_end])
            current_line = sep_end
            if current_line >= end_line:
                break

        entry_line_count = _get_entry_line_count(entry)
        entry_start = current_line
        entry_end = current_line + entry_line_count

        if entry_start < end_line and entry_end > start_line:
            lines = _get_entry_lines(entry)
            vis_start = max(0, start_line - entry_start)
            vis_end = min(entry_line_count, end_line - entry_start)
            result.extend(lines[vis_start:vis_end])

        current_line = entry_end
        if current_line >= end_line:
            break

    return result


def get_transcript_max_scroll_offset(entries: list[TranscriptEntry], window_size: int | None = None) -> int:
    """Calculate the maximum possible scroll offset."""
    if not entries:
        return 0
    total = _compute_total_lines(entries)
    ws = get_transcript_window_size(window_size)
    return max(0, total - ws)


def render_transcript(entries: list[TranscriptEntry], scroll_offset: int, window_size: int | None = None) -> str:
    """Render a windowed view of the transcript."""
    if not entries:
        return ""

    total_lines = _compute_total_lines(entries)
    ws = get_transcript_window_size(window_size)
    max_offset = max(0, total_lines - ws)
    offset = max(0, min(scroll_offset, max_offset))

    end = total_lines - offset
    start = max(0, end - ws)

    visible_lines = _render_visible_window(entries, start, end)
    body = "\n".join(visible_lines)

    if offset == 0:
        return body

    return f"{body}\n\n{SUBTLE}  {ICON_DIVIDER * 2} scroll {offset}/{max_offset} {ICON_DIVIDER * 2}{RESET}"


# ---------------------------------------------------------------------------
# Legacy full-render API
# ---------------------------------------------------------------------------


def _render_transcript_lines(entries: list[TranscriptEntry]) -> list[str]:
    """Render all entries into a list of lines with separators."""
    all_lines: list[str] = []
    for i, entry in enumerate(entries):
        if i > 0:
            all_lines.extend(_SEPARATOR_LINES)
        all_lines.extend(_get_entry_lines(entry))
    return all_lines


def format_transcript_text(entries: list[TranscriptEntry]) -> str:
    """Format transcript entries as plain text (no ANSI) for saving to file."""
    parts = []
    for entry in entries:
        label = "you" if entry.kind == "user" else entry.kind
        if entry.kind == "tool":
            status_text = f" ({entry.status})" if entry.status else ""
            label = f"{entry.toolName or 'tool'}{status_text}"
            if entry.toolSummary:
                label += f"\n  Input: {entry.toolSummary}"
        indented = "\n".join("  " + line for line in entry.body.splitlines())
        parts.append(f"{label}\n{indented}")
    return "\n\n---\n\n".join(parts)
