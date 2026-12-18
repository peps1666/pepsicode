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
    ICON_DIVIDER,
    ICON_DOT,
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

_SEPARATOR_LINES = ["", f"  {SUBTLE}{ICON_DIVIDER * 12}{RESET}", ""]
_SEPARATOR_LINE_COUNT = 3
_DIFF_TOOLS = frozenset({"edit_file", "patch_file", "write_file", "diff_viewer"})
_PATH_TOOLS = frozenset({"read_file", "write_file", "edit_file", "patch_file", "list_files", "file_tree"})
_STATUS_META = {
    "running": (YELLOW, "◌", "running"),
    "error": (BRIGHT_RED, "✖", "failed"),
    "success": (BRAND_LIME, "✓", "done"),
}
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


def _tool_summary(entry: TranscriptEntry, name: str) -> str:
    summary = " ".join(strip_ansi(entry.toolSummary or (entry.body if entry.status == "running" else "")).split())
    if summary == name:
        return ""
    if summary.startswith(name + " "):
        summary = summary[len(name) + 1 :]
    return summary.removeprefix("path=").strip()


def _truncate_target(name: str, target: str, width: int) -> str:
    if name not in _PATH_TOOLS or string_display_width(target) <= width:
        return truncate_plain(target, width)
    path, extras = target, ""
    for marker in (" offset=", " limit=", " replacements="):
        if marker in path:
            path, tail = path.split(marker, 1)
            extras = marker + tail
            break
    sep = max(path.rfind("/"), path.rfind("\\"))
    filename = path[sep + 1 :] if sep >= 0 else ""
    if sep < 0 or not filename:
        return truncate_plain(target, width)
    suffix = filename + extras
    if string_display_width(suffix) > width - 2:
        suffix = filename
    suffix_w = string_display_width(suffix)
    if suffix_w > width - 2:
        return truncate_plain(filename, width)
    budget, used, end = width - suffix_w - 2, 0, 0
    for ch in path[:sep]:
        used += char_display_width(ch)
        if used > budget:
            break
        end += 1
    return f"{path[:end]}…{path[sep]}{suffix}"


def _render_tool_header(name: str, label: str, summary: str, cols: int, color: str, icon: str, status: str) -> str:
    available = max(1, cols - 1)
    right = f"{color}{status}{RESET}" if status else ""
    right_w = string_display_width(right)
    if right and available - right_w - 2 < 12:
        right, right_w = "", 0
    lead = f"{icon} {label}"
    lead_w = string_display_width(lead)
    if right and summary and (available - right_w - 4 - lead_w - 2) < 4 <= (available - 4 - lead_w):
        right, right_w = "", 0
    left_budget = available - right_w - (2 if right else 0)
    lead_budget = max(1, left_budget - 2)
    if lead_w > lead_budget:
        left = f"  {color}{truncate_plain(lead, lead_budget)}{RESET}"
    else:
        left = f"  {color}{icon}{RESET} {BOLD}{label}{RESET}"
        target_budget = lead_budget - string_display_width(lead) - 2
        if summary and target_budget >= 4:
            target = f"$ {summary}" if name == "run_command" and not summary.startswith("$") else summary
            style = ACCENT if name == "run_command" else CYAN if name in _PATH_TOOLS else SUBTLE
            left += f"  {style}{_truncate_target(name, target, target_budget)}{RESET}"
    if string_display_width(left) > left_budget:
        left = truncate_plain(left, left_budget)
    if not right:
        return left
    gap = min(4, max(2, available - string_display_width(left) - right_w))
    return f"{left}{' ' * gap}{right}"


def _looks_like_diff_lines(lines: list[str]) -> bool:
    return any(ln.startswith(("--- ", "+++ ", "@@ ")) for ln in lines) and any(
        ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")) for ln in lines
    )


def render_tool_activity(entry: TranscriptEntry, cols: int, *, agent_hint: bool = False) -> list[str]:
    cols = max(8, cols)
    name = entry.toolName or "tool"
    failed = entry.status == "error"
    color, icon, status = _STATUS_META.get(entry.status or "", (SUBTLE, "·", ""))
    hint = "  · 点击侧边查看" if agent_hint and name in SUBAGENT_TOOLS and cols >= 60 else ""
    header = _render_tool_header(
        name,
        _TOOL_LABELS.get(name, name),
        _tool_summary(entry, name),
        cols - string_display_width(hint),
        color,
        icon,
        status,
    )
    if hint:
        header += f"{SUBTLE}{hint}{RESET}"
    content_w = max(1, cols - 5)
    rail = BRIGHT_RED if failed else BORDER

    def row(prefix: str, text: str, style: str = "", bg: str = "", *, prestyled: bool = False) -> str:
        text = truncate_plain(text if prestyled else strip_ansi(text).expandtabs(4), content_w)
        if not strip_ansi(text):
            return f"  {rail}{prefix}{RESET}"
        styled = text if prestyled else (f"{style}{text}{RESET}" if style else text)
        return f"  {rail}{prefix}{RESET} {paint_row(styled, content_w, bg) if bg else styled}"

    if entry.status == "running":
        return [header]
    if entry.collapsed and not failed and (name != "run_command" or not entry.toolSummary):
        return [header, row("╰", " ".join(strip_ansi(entry.collapsedSummary or "").split()) or "No output", SUBTLE)]
    if entry.collapsePhase and not entry.collapsed and not failed:
        return [header, row("╰", f"collapsing{'.' * entry.collapsePhase}", SUBTLE)]
    raw_lines = (entry.body or "").splitlines()
    while raw_lines and not raw_lines[0].strip():
        raw_lines.pop(0)
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return [header, row("╰", "No output", SUBTLE)]
    max_rows = 8 if failed else 6
    clean_lines = [strip_ansi(raw).expandtabs(4) for raw in raw_lines]
    is_diff = name in _DIFF_TOOLS or _looks_like_diff_lines(clean_lines)
    items = (
        [(ln, "", bg, True) for ln, bg in style_diff_lines(clean_lines)]
        if is_diff
        else [
            (raw, BRIGHT_RED if raw.lstrip().startswith(("ERROR:", "Error:", "error:")) else "", "", False)
            for raw in clean_lines
        ]
    )
    output: list[tuple[str, str, str, bool]] = []
    truncated = False
    for text, style, bg, prestyled in items:
        for part in wrap_text(text, content_w).split("\n"):
            if len(output) >= max_rows:
                truncated = True
                break
            output.append((part, style, bg, prestyled))
        if truncated:
            break
    lines = [header, *(row("│", part, style or SUBTLE, bg, prestyled=pre) for part, style, bg, pre in output)]
    if truncated:
        lines.append(row("╰", "… output continues · /transcript-save <path>" if content_w > 3 else "…", SUBTLE))
    return lines


def _render_user_card(body: str, width: int, body_width: int, *, indent: str = "") -> list[str]:
    stripe = f"{indent}{BRAND_LIME}▎{RESET}"
    edge = paint_row(stripe, width, USER_BG)
    rows = [edge]
    for raw in (body or "").splitlines() or [""]:
        rows.extend(
            paint_row(f"{stripe}  {p}", width, USER_BG) if p else edge for p in wrap_text(raw, body_width).split("\n")
        )
    rows.append(edge)
    return rows


def _render_transcript_entry(entry: TranscriptEntry) -> str:
    if entry.kind == "user":
        width = max(8, _cached_terminal_size()[0] - 6)
        return "\n".join(_render_user_card(entry.body, width, max(2, width - 6), indent="  "))
    if entry.kind == "assistant":
        if entry.status == "error":
            return f"{BRIGHT_RED}{BOLD}Error{RESET}\n" + "\n".join(
                "  " + ln for ln in render_markdownish(entry.body).split("\n")
            )
        return render_markdownish(parse_assistant_text(entry.body)[0])
    if entry.kind == "progress":
        body = render_markdownish(parse_assistant_text(entry.body)[0])
        return f"{ACCENT}{ICON_DOT}{RESET} {SUBTLE}progress{RESET}\n" + "\n".join("  " + ln for ln in body.split("\n"))
    if entry.kind == "thinking":
        return f"{ACCENT}✻{RESET} {SUBTLE}thinking{RESET}\n" + "\n".join(
            "  " + ln for ln in f"{SUBTLE}{entry.body}{RESET}".split("\n")
        )
    if entry.kind == "tool":
        return "\n".join(render_tool_activity(entry, max(8, _cached_terminal_size()[0] - 4)))
    return ""


def get_transcript_window_size(window_size: int | None = None) -> int:
    return max(1, window_size) if window_size is not None else max(1, _cached_terminal_size()[1] - 15)


_entry_cache: dict[int, tuple[tuple, list[str]]] = {}
_CACHE_MAX_SIZE = 500
_line_count_cache: dict[int, tuple[tuple, int]] = {}
_LINE_COUNT_CACHE_MAX_SIZE = 8192


def _entry_cache_key(entry: TranscriptEntry) -> tuple:
    return (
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


def _remember_entry(cache: dict, entry_id: int, value: tuple, limit: int) -> None:
    if entry_id not in cache and len(cache) >= limit:
        for key in list(cache)[: limit // 2]:
            del cache[key]
    cache[entry_id] = value


def _get_entry_lines(entry: TranscriptEntry) -> list[str]:
    state, eid = _entry_cache_key(entry), id(entry)
    cached = _entry_cache.get(eid)
    if cached is not None and cached[0] == state:
        return cached[1]
    lines = _render_transcript_entry(entry).split("\n")
    _remember_entry(_entry_cache, eid, (state, lines), _CACHE_MAX_SIZE)
    return lines


def _get_entry_line_count(entry: TranscriptEntry) -> int:
    state, eid = _entry_cache_key(entry), id(entry)
    cached = _line_count_cache.get(eid)
    if cached is not None and cached[0] == state:
        return cached[1]
    count = len(_get_entry_lines(entry))
    _remember_entry(_line_count_cache, eid, (state, count), _LINE_COUNT_CACHE_MAX_SIZE)
    return count


def _compute_total_lines(entries: list[TranscriptEntry]) -> int:
    return sum(_get_entry_line_count(e) for e in entries) + _SEPARATOR_LINE_COUNT * max(0, len(entries) - 1)


def _render_visible_window(entries: list[TranscriptEntry], start_line: int, end_line: int) -> list[str]:
    result: list[str] = []
    cur = 0
    for i, entry in enumerate(entries):
        chunks = (
            (_SEPARATOR_LINE_COUNT, lambda: _SEPARATOR_LINES),
            (_get_entry_line_count(entry), lambda e=entry: _get_entry_lines(e)),
        )
        for count, get_rows in chunks if i > 0 else chunks[1:]:
            end = cur + count
            if cur < end_line and end > start_line:
                result.extend(get_rows()[max(0, start_line - cur) : min(count, end_line - cur)])
            cur = end
            if cur >= end_line:
                return result
    return result


def get_transcript_max_scroll_offset(entries: list[TranscriptEntry], window_size: int | None = None) -> int:
    return max(0, _compute_total_lines(entries) - get_transcript_window_size(window_size)) if entries else 0


def render_transcript(entries: list[TranscriptEntry], scroll_offset: int, window_size: int | None = None) -> str:
    if not entries:
        return ""
    total, ws = _compute_total_lines(entries), get_transcript_window_size(window_size)
    max_offset = max(0, total - ws)
    offset = max(0, min(scroll_offset, max_offset))
    end = total - offset
    body = "\n".join(_render_visible_window(entries, max(0, end - ws), end))
    return (
        body
        if offset == 0
        else f"{body}\n\n{SUBTLE}  {ICON_DIVIDER * 2} scroll {offset}/{max_offset} {ICON_DIVIDER * 2}{RESET}"
    )


def format_transcript_text(entries: list[TranscriptEntry]) -> str:
    parts = []
    for e in entries:
        if e.kind == "tool":
            label = f"{e.toolName or 'tool'}{f' ({e.status})' if e.status else ''}"
            if e.toolSummary:
                label += f"\n  Input: {e.toolSummary}"
        else:
            label = "you" if e.kind == "user" else e.kind
        parts.append(f"{label}\n" + "\n".join("  " + ln for ln in e.body.splitlines()))
    return "\n\n---\n\n".join(parts)
