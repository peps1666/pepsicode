"""Transcript selection, clipboard copying and mouse scrolling."""

from __future__ import annotations

import os
from collections.abc import Callable

from pepsicode.tui.chrome import strip_ansi
from pepsicode.tui.input_parser import KeyEvent, MouseEvent, ParsedInputEvent, WheelEvent
from pepsicode.tui.screen import Selection, slice_columns
from pepsicode.tui.transcript import get_transcript_max_scroll_offset

from .legacy_renderer import _get_transcript_body_lines
from .state import ScreenState, TtyAppArgs


def _get_max_transcript_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    return get_transcript_max_scroll_offset(state.transcript, _get_transcript_body_lines(args, state))


def _scroll_transcript_by(args: TtyAppArgs, state: ScreenState, delta: int) -> bool:
    from . import app

    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = app._get_stream_max_scroll_offset(args, state)
    next_offset = max(0, min(max_offset, state.transcript_scroll_offset + delta))
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    return True


def _jump_transcript_to_edge(args: TtyAppArgs, state: ScreenState, target: str) -> bool:
    from . import app

    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = app._get_stream_max_scroll_offset(args, state)
    next_offset = max_offset if target == "top" else 0
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = target == "top"
    return True


def _selected_text(state: ScreenState) -> str:
    """Return plain text for the active transcript or screen selection."""
    sel = state.transcript_selection
    if sel is not None and not sel.is_empty:
        lines = state.transcript_rendered_lines
        if not lines:
            return ""
        (start_line, _), (end_line, _) = sel.ordered()
        picked: list[str] = []
        for line_idx in range(max(0, start_line), min(end_line, len(lines) - 1) + 1):
            span = sel.columns_for_row(line_idx)
            if span is not None:
                end_col = min(span[1], state.transcript_content_cols) if state.transcript_content_cols > 0 else span[1]
                picked.append(slice_columns(strip_ansi(lines[line_idx]), span[0], end_col).rstrip())
        return "\n".join(picked).strip("\n")
    return state.frame_renderer.selected_text()


def _copy_selection(state: ScreenState) -> None:
    from . import app

    text = _selected_text(state)
    if text:
        app.copy_to_clipboard(text)
        state.selection_notice = f"Copied {len(text)} chars"


def _screen_to_transcript_cell(state: ScreenState, y: int, x: int) -> tuple[int, int] | None:
    """Map a 0-based screen cell to a ``(transcript_line, col)`` document cell."""
    if not state.transcript_window_rows or not state.transcript_rendered_lines:
        return None
    valid_lines = [idx for idx in state.transcript_window_rows if idx is not None]
    if not valid_lines:
        return None
    max_col = max(0, state.transcript_content_cols - 1)
    col = max(0, min(x, max_col))
    rel_y = y - state.transcript_top_row
    if rel_y < 0:
        return (valid_lines[0], 0)
    if rel_y >= len(state.transcript_window_rows):
        return (valid_lines[-1], max_col)
    line_idx = state.transcript_window_rows[rel_y]
    if line_idx is None:
        return (valid_lines[0], col)
    return (line_idx, col)


def _scroll_transcript_state(args: TtyAppArgs | None, state: ScreenState, delta: int) -> bool:
    if args is not None:
        return _scroll_transcript_by(args, state, delta)
    if state.transcript_view_height <= 0:
        return False
    max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
    next_offset = max(0, min(max_offset, state.transcript_scroll_offset + delta))
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    return True


def _sync_transcript_selection_after_scroll(state: ScreenState, y: int, x: int) -> None:
    from .stream_renderer import _stream_window_rows

    if state.transcript_selection is None or state.transcript_view_height <= 0:
        return
    state.transcript_window_rows = _stream_window_rows(
        state.transcript_total_lines, state.transcript_scroll_offset, state.transcript_view_height
    )
    t_cell = _screen_to_transcript_cell(state, y, x)
    if t_cell is not None:
        state.transcript_selection.focus = t_cell


def _selection_autoscroll_delta(state: ScreenState, y: int) -> int:
    if state.transcript_view_height <= 0:
        return 0
    top = state.transcript_top_row
    bottom = top + state.transcript_view_height - 1
    if y <= top:
        return 2 if y < top else 1
    if y >= bottom:
        return -2 if y > bottom else -1
    return 0


def _tick_selection_autoscroll(args: TtyAppArgs, state: ScreenState, now: float) -> bool:
    """Continue scrolling the transcript while holding a drag on the top/bottom edge."""
    if (
        not state.selection_dragging
        or state.transcript_selection is None
        or state.selection_drag_pos is None
        or state.transcript_view_height <= 0
    ):
        return False
    if now - state.selection_autoscroll_at < 0.06:
        return False
    y, x = state.selection_drag_pos
    delta = _selection_autoscroll_delta(state, y)
    if not delta:
        return False
    if _scroll_transcript_state(args, state, delta):
        state.selection_autoscroll_at = now
        _sync_transcript_selection_after_scroll(state, y, x)
        return True
    return False


def _selection_scroll_deadline(state: ScreenState) -> float | None:
    if not state.selection_dragging or state.transcript_selection is None or state.selection_drag_pos is None:
        return None
    delta = _selection_autoscroll_delta(state, state.selection_drag_pos[0])
    maximum = state.transcript_total_lines - state.transcript_view_height
    if (delta > 0 and state.transcript_scroll_offset < maximum) or (delta < 0 and state.transcript_scroll_offset > 0):
        return state.selection_autoscroll_at + 0.06
    return None


def _clear_selection_state(state: ScreenState) -> None:
    state.frame_renderer.selection = None
    state.frame_renderer.row_highlights = None
    state.transcript_selection = None
    state.selection_dragging = False
    state.selection_drag_pos = None
    state.selection_notice = None


def _handle_scrollbar_mouse_event(state: ScreenState, event: MouseEvent, rerender: Callable[[], None]) -> bool:
    """Handle press/drag/release on the transcript scrollbar. Returns True if consumed."""
    rect = state.scrollbar_rect
    if state.scrollbar_dragging:
        if rect is not None and event.action in ("drag", "release"):
            _, sb_top, sb_height, _, thumb_height = rect
            max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
            new_offset = _scrollbar_offset_from_y(
                sb_top, sb_height, thumb_height, state.scrollbar_drag_offset, max_offset, event.y
            )
            state.transcript_scroll_offset = new_offset
            state.user_scrolled_away = new_offset > 0
        if event.action == "release":
            state.scrollbar_dragging = False
        rerender()
        return True

    if event.action != "press" or rect is None:
        return False
    sb_col, sb_top, sb_height, thumb_top, thumb_height = rect
    hit_col = event.x == sb_col or (state.agent_panel_start_col is None and event.x == sb_col + 1)
    if not (sb_top <= event.y < sb_top + sb_height and hit_col):
        return False
    state.selection_dragging = False
    state.selection_drag_pos = None
    rel_y = event.y - sb_top
    if thumb_top <= rel_y < thumb_top + thumb_height:
        state.scrollbar_drag_offset = rel_y - thumb_top
    else:
        state.scrollbar_drag_offset = thumb_height // 2
        max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
        new_offset = _scrollbar_offset_from_y(
            sb_top, sb_height, thumb_height, state.scrollbar_drag_offset, max_offset, event.y
        )
        state.transcript_scroll_offset = new_offset
        state.user_scrolled_away = new_offset > 0
    state.scrollbar_dragging = True
    rerender()
    return True


def _handle_selection_event(
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    args: TtyAppArgs | None = None,
) -> bool:
    """Drag to select text (across transcript scroll) and copy via shortcut. Returns True if consumed.

    Mouse capture (needed for wheel scrolling) stops the terminal from
    selecting text itself, so the app draws the selection and copies it on shortcut.
    """
    from . import app
    from .events import _is_copy_shortcut

    renderer = state.frame_renderer
    if isinstance(event, MouseEvent):
        if _handle_scrollbar_mouse_event(state, event, rerender):
            return True
        cell = (event.y, event.x)
        if event.action == "press":
            in_transcript = (
                bool(state.transcript_window_rows)
                and state.transcript_top_row <= event.y < state.transcript_top_row + len(state.transcript_window_rows)
                and 0 <= event.x < state.transcript_content_cols
            )
            t_cell = _screen_to_transcript_cell(state, event.y, event.x) if in_transcript else None
            if t_cell is not None:
                state.transcript_selection = Selection(anchor=t_cell, focus=t_cell)
                renderer.selection = None
            else:
                state.transcript_selection = None
                renderer.selection = Selection(anchor=cell, focus=cell)
            renderer.row_highlights = None
            state.selection_dragging = True
            state.selection_drag_pos = None
            state.selection_notice = None
        elif state.selection_dragging and state.transcript_selection is not None:
            if event.action == "drag":
                state.selection_drag_pos = cell
                delta = _selection_autoscroll_delta(state, event.y)
                if delta and _scroll_transcript_state(args, state, delta):
                    state.selection_autoscroll_at = app._ui_clock()
                    _sync_transcript_selection_after_scroll(state, event.y, event.x)
                else:
                    t_cell = _screen_to_transcript_cell(state, event.y, event.x)
                    if t_cell is not None:
                        state.transcript_selection.focus = t_cell
            elif event.action == "release":
                t_cell = _screen_to_transcript_cell(state, event.y, event.x)
                if t_cell is not None:
                    state.transcript_selection.focus = t_cell
                state.selection_dragging = False
                state.selection_drag_pos = None
                if state.transcript_selection.is_empty:
                    state.transcript_selection = None
                    renderer.row_highlights = None
                    if t_cell is not None:
                        if trace_id := state.subagent_row_traces.get(event.y):
                            if state.sidebar_mode == "closed":
                                state.sidebar_mode = "open"
                            state.agent_panel_selected_id = trace_id
                            state.agent_panel_detail_scroll = 0
                        elif (group_id := state.activity_header_rows.get(event.y)) is not None:
                            _toggle_activity_group(state, group_id, event.y)
        elif state.selection_dragging and renderer.selection is not None:
            renderer.selection.focus = cell
            if event.action == "drag":
                state.selection_drag_pos = cell
            elif event.action == "release":
                state.selection_dragging = False
                state.selection_drag_pos = None
                if renderer.selection.is_empty:
                    renderer.selection = None
                    if state.agent_panel_start_col is not None and event.x >= state.agent_panel_start_col:
                        action = state.agent_panel_actions.get(event.y)
                        if action and action[0] == "page":
                            state.agent_panel_offset = action[1]
                        elif action and action[0] in {"detail", "back"}:
                            state.agent_panel_selected_id = action[1]
                            state.agent_panel_detail_scroll = 0
                        elif action and action[0] == "scroll":
                            state.agent_panel_detail_scroll += action[1]
                        rerender()
                        return True
                    # A plain click on an activity header folds/unfolds it.
                    group_id = state.activity_header_rows.get(event.y)
                    if group_id is not None:
                        _toggle_activity_group(state, group_id, event.y)
        rerender()
        return True

    has_transcript_sel = state.transcript_selection is not None and not state.transcript_selection.is_empty
    has_screen_sel = renderer.selection is not None and not renderer.selection.is_empty
    has_selection = has_transcript_sel or has_screen_sel
    if not has_selection and state.selection_notice is None:
        return False
    if isinstance(event, WheelEvent):
        if state.transcript_selection is not None:
            return False
        _clear_selection_state(state)
        rerender()
        return False
    # Copy shortcut right after selecting copies without quitting.
    if _is_copy_shortcut(event) and has_selection:
        _copy_selection(state)
        state.selection_dragging = False
        rerender()
        return True
    if isinstance(event, KeyEvent) and event.name == "escape" and has_selection:
        _clear_selection_state(state)
        rerender()
        return True
    _clear_selection_state(state)
    rerender()
    return False


def _scrollbar_offset_from_y(
    sb_top: int,
    sb_height: int,
    thumb_height: int,
    drag_offset: int,
    max_offset: int,
    y: int,
) -> int:
    """Convert a screen Y coordinate into a transcript scroll offset."""
    if max_offset <= 0:
        return 0
    track_span = max(0, sb_height - thumb_height)
    if track_span <= 0:
        return 0
    new_thumb_top = max(0, min(track_span, (y - sb_top) - drag_offset))
    return round((1.0 - new_thumb_top / track_span) * max_offset)


def _project_transcript_highlights(
    state: ScreenState,
    window_rows: list[int | None],
    total: int,
    header_height: int,
) -> None:
    """Project document-space transcript selection onto visible screen row spans."""
    sel = state.transcript_selection
    if sel is None or sel.is_empty or total <= 0:
        state.frame_renderer.row_highlights = None
        return
    max_line = total - 1
    max_col = max(0, state.transcript_content_cols - 1)
    anchor = (max(0, min(sel.anchor[0], max_line)), max(0, min(sel.anchor[1], max_col)))
    focus = (max(0, min(sel.focus[0], max_line)), max(0, min(sel.focus[1], max_col)))
    state.transcript_selection = Selection(anchor=anchor, focus=focus)
    highlights: dict[int, tuple[int, int]] = {}
    for row_idx, line_idx in enumerate(window_rows):
        if line_idx is None:
            continue
        span = state.transcript_selection.columns_for_row(line_idx)
        if span is not None:
            end_col = min(span[1], state.transcript_content_cols)
            if span[0] < end_col:
                highlights[header_height + row_idx] = (span[0], end_col)
    state.frame_renderer.row_highlights = highlights
    state.frame_renderer.selection = None


def _toggle_activity_group(state: ScreenState, group_id: int, row: int | None = None) -> None:
    if group_id in state.expanded_activity_groups:
        state.expanded_activity_groups.discard(group_id)
    else:
        state.expanded_activity_groups.add(group_id)
    state.activity_anchor = (group_id, row) if row is not None else None
