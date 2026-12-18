from __future__ import annotations

from dataclasses import dataclass

from .chrome import (
    ACCENT,
    BOLD,
    DIM,
    ICON_PROMPT,
    RESET,
    REVERSE,
    char_display_width,
    string_display_width,
    truncate_plain,
)


@dataclass(frozen=True)
class _VisualRow:
    start_offset: int
    end_offset: int
    cells: tuple[tuple[int, str, int], ...]
    ends_with_newline: bool
    newline_offset: int | None


def _is_row_eol(row: _VisualRow, row_idx: int, total_rows: int, offset: int) -> bool:
    return (row.newline_offset is not None and row.end_offset <= offset <= row.newline_offset + 1) or (
        row_idx == total_rows - 1 and offset >= row.end_offset
    )


def render_input_prompt(
    current_input: str, cursor_offset: int, width: int | None = None, hint: str = "Ask anything..."
) -> str:
    prompt_icon = f"{ACCENT}{BOLD}{ICON_PROMPT}{RESET}"
    if not current_input:
        if width is not None:
            hint = truncate_plain(hint, max(0, width - 3))
        return (
            f" {prompt_icon} {REVERSE}{hint[0]}{RESET}{DIM}{hint[1:]}{RESET}"
            if hint
            else f" {prompt_icon} {REVERSE} {RESET}"
        )
    offset = max(0, min(cursor_offset, len(current_input)))
    vis = current_input.replace("\n", "↵").replace("\r", "↵").replace("\t", " ")
    before, current, after = vis[:offset], (vis[offset] if offset < len(vis) else " "), vis[offset + 1 :]
    avail = max(2, width - 3) if width is not None else None
    if avail is not None and string_display_width(before + current + after) > avail:
        start, used, left_budget = offset, 0, max(0, avail - char_display_width(current) - 2)
        while start > 0 and used + char_display_width(vis[start - 1]) <= left_budget:
            start -= 1
            used += char_display_width(vis[start])
        before = ("‹" if start else "") + vis[start:offset]
        rem, tail, used = avail - string_display_width(before + current), [], 0
        for ch in after:
            cw = char_display_width(ch)
            if used + cw > max(0, rem - 1):
                break
            tail.append(ch)
            used += cw
        after = "".join(tail) + ("›" if len(tail) < len(after) and rem else "")
    return f" {prompt_icon} {before}{REVERSE}{BOLD}{current}{RESET}{after}"


def layout_input_lines(current_input: str, content_width: int) -> list[_VisualRow]:
    content_width = max(2, content_width)
    rows: list[_VisualRow] = []
    row_start = col = i = 0
    cells: list[tuple[int, str, int]] = []
    n = len(current_input)

    def flush(end_off: int, *, nl: int | None = None) -> None:
        nonlocal cells, col
        rows.append(_VisualRow(row_start, end_off, tuple(cells), nl is not None, nl))
        cells, col = [], 0

    while i < n:
        ch = current_input[i]
        if ch in ("\n", "\r"):
            flush(i, nl=i)
            i += 2 if ch == "\r" and i + 1 < n and current_input[i + 1] == "\n" else 1
            row_start = i
            continue
        disp = " " if ch == "\t" else ch
        cw = char_display_width(disp)
        if cw > 0 and col + cw > content_width and cells:
            flush(i)
            row_start = i
        cells.append((i, disp, cw))
        col += cw
        i += 1
    flush(n)
    return rows


def _locate_cursor(rows: list[_VisualRow], cursor_offset: int, content_width: int) -> tuple[int, int, bool]:
    for row_idx, row in enumerate(rows):
        col = 0
        for c_off, _, cw in row.cells:
            if c_off == cursor_offset:
                return row_idx, col, False
            col += cw
        if _is_row_eol(row, row_idx, len(rows), cursor_offset):
            return (row_idx + 1, 0, True) if col + 1 > content_width else (row_idx, col, False)
    return len(rows) - 1, 0, False


def render_multiline_input(
    current_input: str,
    cursor_offset: int,
    width: int,
    *,
    max_lines: int = 6,
    scroll_row: int = 0,
    hint: str = "Ask anything...",
) -> tuple[list[str], int, int, int]:
    max_lines = max(1, max_lines)
    if max_lines <= 1 or width < 8 or not current_input:
        return [render_input_prompt(current_input, cursor_offset, width=width, hint=hint)], 0, 0, 1
    offset, content_w = max(0, min(cursor_offset, len(current_input))), max(2, width - 3)
    rows = layout_input_lines(current_input, content_w)
    cursor_row, _, needs_extra = _locate_cursor(rows, offset, content_w)
    prompt_icon = f"{ACCENT}{BOLD}{ICON_PROMPT}{RESET}"
    rendered: list[str] = []
    for row_idx, row in enumerate(rows):
        parts = [f" {prompt_icon} " if row_idx == 0 else "   "]
        cursor_in = False
        for c_off, disp, _ in row.cells:
            if c_off == offset:
                parts.append(f"{REVERSE}{BOLD}{disp}{RESET}")
                cursor_in = True
            else:
                parts.append(disp)
        is_eol = not cursor_in and _is_row_eol(row, row_idx, len(rows), offset)
        if is_eol and not needs_extra:
            parts.append(f"{REVERSE}{BOLD} {RESET}")
        rendered.append("".join(parts))
        if is_eol and needs_extra:
            rendered.append(f"   {REVERSE}{BOLD} {RESET}")
    total_rows = len(rendered)
    max_scroll = max(0, total_rows - max_lines)
    scroll_row = max(0, min(scroll_row, max_scroll))
    if cursor_row < scroll_row:
        scroll_row = cursor_row
    elif cursor_row >= scroll_row + max_lines:
        scroll_row = cursor_row - max_lines + 1
    scroll_row = max(0, min(scroll_row, max_scroll))
    return rendered[scroll_row : scroll_row + max_lines], scroll_row, cursor_row, total_rows


def move_cursor_vertical(current_input: str, cursor_offset: int, width: int, direction: int) -> int | None:
    if not current_input or direction not in (-1, 1):
        return None
    content_w = max(2, width - 3)
    rows = layout_input_lines(current_input, content_w)
    cur_row, cur_col, needs_extra = _locate_cursor(rows, max(0, min(cursor_offset, len(current_input))), content_w)
    if needs_extra:
        cur_row, cur_col = cur_row - 1, content_w
    target_idx = cur_row + direction
    if not 0 <= target_idx < len(rows):
        return None
    target = rows[target_idx]
    if not target.cells:
        return target.start_offset
    candidates: list[tuple[int, int]] = []
    col = 0
    for c_off, _, cw in target.cells:
        candidates.append((col, c_off))
        col += cw
    if target.ends_with_newline or target_idx == len(rows) - 1:
        candidates.append((col, target.end_offset))
    return min(candidates, key=lambda item: (abs(item[0] - cur_col), item[1]))[1]


def line_edge_offset(current_input: str, cursor_offset: int, edge: str) -> int:
    offset = max(0, min(cursor_offset, len(current_input)))
    if edge == "home":
        prev_nl = current_input.rfind("\n", 0, offset)
        return 0 if prev_nl < 0 else prev_nl + 1
    next_nl = current_input.find("\n", offset)
    return len(current_input) if next_nl < 0 else next_nl
