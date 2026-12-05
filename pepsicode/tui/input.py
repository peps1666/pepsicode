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


def render_input_prompt(
    current_input: str, cursor_offset: int, width: int | None = None, hint: str = "Ask anything..."
) -> str:
    """A prompt with a horizontal viewport that always includes the cursor."""
    prompt_icon = f"{ACCENT}{BOLD}{ICON_PROMPT}{RESET}"
    if not current_input:
        if width is not None:
            hint = truncate_plain(hint, max(0, width - 3))
        if hint:
            return f" {prompt_icon} {REVERSE}{hint[0]}{RESET}{DIM}{hint[1:]}{RESET}"
        return f" {prompt_icon} {REVERSE} {RESET}"

    offset = max(0, min(cursor_offset, len(current_input)))
    # Show pasted newlines on one row without changing the submitted input.
    visible_input = current_input.replace("\n", "↵").replace("\r", "↵").replace("\t", " ")
    before = visible_input[:offset]
    current = visible_input[offset] if offset < len(visible_input) else " "
    after = visible_input[offset + 1 :]
    available = max(2, width - 3) if width is not None else None
    if available is not None and string_display_width(before + current + after) > available:
        start = offset
        used = 0
        left_budget = max(0, available - char_display_width(current) - 2)
        while start > 0 and used + char_display_width(visible_input[start - 1]) <= left_budget:
            start -= 1
            used += char_display_width(visible_input[start])
        before = ("‹" if start else "") + visible_input[start:offset]
        remaining = available - string_display_width(before + current)
        tail: list[str] = []
        used = 0
        for char in after:
            if used + char_display_width(char) > max(0, remaining - 1):
                break
            tail.append(char)
            used += char_display_width(char)
        after = "".join(tail) + ("›" if len(tail) < len(after) and remaining else "")

    return f" {prompt_icon} {before}{REVERSE}{BOLD}{current}{RESET}{after}"


def layout_input_lines(current_input: str, content_width: int) -> list[_VisualRow]:
    """Lay out ``current_input`` into display-width-bounded visual rows."""
    content_width = max(2, content_width)
    rows: list[_VisualRow] = []
    row_start = 0
    cells: list[tuple[int, str, int]] = []
    col = 0
    i = 0
    n = len(current_input)

    while i < n:
        ch = current_input[i]
        if ch in ("\n", "\r"):
            rows.append(
                _VisualRow(
                    start_offset=row_start,
                    end_offset=i,
                    cells=tuple(cells),
                    ends_with_newline=True,
                    newline_offset=i,
                )
            )
            step = 2 if (ch == "\r" and i + 1 < n and current_input[i + 1] == "\n") else 1
            i += step
            row_start = i
            cells = []
            col = 0
            continue

        disp = " " if ch == "\t" else ch
        cw = char_display_width(disp)
        if cw > 0 and col + cw > content_width and cells:
            rows.append(
                _VisualRow(
                    start_offset=row_start,
                    end_offset=i,
                    cells=tuple(cells),
                    ends_with_newline=False,
                    newline_offset=None,
                )
            )
            row_start = i
            cells = []
            col = 0
        cells.append((i, disp, cw))
        col += cw
        i += 1

    rows.append(
        _VisualRow(
            start_offset=row_start,
            end_offset=n,
            cells=tuple(cells),
            ends_with_newline=False,
            newline_offset=None,
        )
    )
    return rows


def _locate_cursor(rows: list[_VisualRow], cursor_offset: int, content_width: int) -> tuple[int, int, bool]:
    """Return ``(visual_row, display_col, needs_extra_cursor_row)`` for ``cursor_offset``."""
    for row_idx, row in enumerate(rows):
        col = 0
        for c_off, _, cw in row.cells:
            if c_off == cursor_offset:
                return row_idx, col, False
            col += cw
        is_eol = (row.newline_offset is not None and row.end_offset <= cursor_offset <= row.newline_offset + 1) or (
            row_idx == len(rows) - 1 and cursor_offset >= row.end_offset
        )
        if is_eol:
            if col + 1 > content_width:
                return row_idx + 1, 0, True
            return row_idx, col, False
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
    """Render an auto-wrapping multi-line prompt with vertical scrolling.

    Returns ``(visible_lines, next_scroll_row, cursor_row, total_rows)``.
    """
    max_lines = max(1, max_lines)
    if max_lines <= 1 or width < 8 or not current_input:
        return [render_input_prompt(current_input, cursor_offset, width=width, hint=hint)], 0, 0, 1

    offset = max(0, min(cursor_offset, len(current_input)))
    content_width = max(2, width - 3)
    rows = layout_input_lines(current_input, content_width)
    cursor_row, _, needs_extra_row = _locate_cursor(rows, offset, content_width)

    prompt_icon = f"{ACCENT}{BOLD}{ICON_PROMPT}{RESET}"
    rendered: list[str] = []
    for row_idx, row in enumerate(rows):
        prefix = f" {prompt_icon} " if row_idx == 0 else "   "
        parts: list[str] = [prefix]
        cursor_in_cells = False
        for c_off, disp, _ in row.cells:
            if c_off == offset:
                parts.append(f"{REVERSE}{BOLD}{disp}{RESET}")
                cursor_in_cells = True
            else:
                parts.append(disp)
        is_eol = not cursor_in_cells and (
            (row.newline_offset is not None and row.end_offset <= offset <= row.newline_offset + 1)
            or (row_idx == len(rows) - 1 and offset >= row.end_offset)
        )
        if is_eol and not needs_extra_row:
            parts.append(f"{REVERSE}{BOLD} {RESET}")
        rendered.append("".join(parts))
        if is_eol and needs_extra_row:
            rendered.append(f"   {REVERSE}{BOLD} {RESET}")

    total_rows = len(rendered)
    max_scroll = max(0, total_rows - max_lines)
    scroll_row = max(0, min(scroll_row, max_scroll))
    if cursor_row < scroll_row:
        scroll_row = cursor_row
    elif cursor_row >= scroll_row + max_lines:
        scroll_row = cursor_row - max_lines + 1
    scroll_row = max(0, min(scroll_row, max_scroll))

    visible = rendered[scroll_row : scroll_row + max_lines]
    return visible, scroll_row, cursor_row, total_rows


def move_cursor_vertical(current_input: str, cursor_offset: int, width: int, direction: int) -> int | None:
    """Move cursor one visual line up (``direction=-1``) or down (``direction=+1``).

    Returns the new character offset, or ``None`` if already on the boundary row.
    """
    if not current_input or direction not in (-1, 1):
        return None
    content_width = max(2, width - 3)
    rows = layout_input_lines(current_input, content_width)
    offset = max(0, min(cursor_offset, len(current_input)))
    cur_row, cur_col, needs_extra_row = _locate_cursor(rows, offset, content_width)
    if needs_extra_row:
        # Cursor is visually on the wrapped continuation row after row `cur_row - 1`.
        cur_row -= 1
        cur_col = content_width

    target_idx = cur_row + direction
    if not (0 <= target_idx < len(rows)):
        return None

    target = rows[target_idx]
    if not target.cells:
        return target.start_offset

    candidates: list[tuple[int, int]] = []
    col = 0
    for c_off, _, cw in target.cells:
        candidates.append((col, c_off))
        col += cw
    # For rows ending in a newline or the final row, the position right after
    # the last cell belongs to this same visual row. Soft-wrapped rows hand
    # `target.end_offset` over to the next row's first cell.
    if target.ends_with_newline or target_idx == len(rows) - 1:
        candidates.append((col, target.end_offset))

    best_col, best_offset = min(candidates, key=lambda item: (abs(item[0] - cur_col), item[1]))
    _ = best_col
    return best_offset


def line_edge_offset(current_input: str, cursor_offset: int, edge: str) -> int:
    """Return the start (``'home'``) or end (``'end'``) offset of the logical line at ``cursor_offset``."""
    offset = max(0, min(cursor_offset, len(current_input)))
    if edge == "home":
        prev_nl = current_input.rfind("\n", 0, offset)
        return 0 if prev_nl < 0 else prev_nl + 1
    next_nl = current_input.find("\n", offset)
    return len(current_input) if next_nl < 0 else next_nl
