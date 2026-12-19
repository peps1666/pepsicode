"""Transcript selection, clipboard copying and mouse scrolling."""

from __future__ import annotations

import os
from collections.abc import Callable

from pepsicode.tui.input_parser import KeyEvent, MouseEvent, ParsedInputEvent, WheelEvent
from pepsicode.tui.screen import Selection
from pepsicode.tui.transcript import get_transcript_max_scroll_offset

from .legacy_renderer import _get_transcript_body_lines
from .state import ScreenState, TtyAppArgs


def _get_max_transcript_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    return get_transcript_max_scroll_offset(state.transcript, _get_transcript_body_lines(args, state))


def _max_offset_for(args: TtyAppArgs | None, state: ScreenState) -> int:
    if args is None:
        return max(0, state.transcript_total_lines - state.transcript_view_height)
    from . import app

    return (
        _get_max_transcript_scroll_offset(args, state)
        if os.environ.get("pepsicode_LEGACY_TUI") == "1"
        else app._get_stream_max_scroll_offset(args, state)
    )


def _apply_scroll_offset(state: ScreenState, next_offset: int, *, scrolled_away: bool | None = None) -> bool:
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = (next_offset > 0) if scrolled_away is None else scrolled_away
    return True


def _scroll_transcript_by(args: TtyAppArgs, state: ScreenState, delta: int) -> bool:
    return _apply_scroll_offset(
        state, max(0, min(_max_offset_for(args, state), state.transcript_scroll_offset + delta))
    )


def _jump_transcript_to_edge(args: TtyAppArgs, state: ScreenState, target: str) -> bool:
    next_offset = _max_offset_for(args, state) if target == "top" else 0
    return _apply_scroll_offset(state, next_offset, scrolled_away=target == "top")


def _scroll_transcript_state(args: TtyAppArgs | None, state: ScreenState, delta: int) -> bool:
    if args is None and state.transcript_view_height <= 0:
        return False
    return _apply_scroll_offset(
        state, max(0, min(_max_offset_for(args, state), state.transcript_scroll_offset + delta))
    )


def _selected_text(state: ScreenState) -> str:
    sel = state.transcript_selection
    if sel is not None and not sel.is_empty:
        return sel.extract_text(state.transcript_rendered_lines, max_col=state.transcript_content_cols)
    return state.frame_renderer.selected_text()


def _copy_selection(state: ScreenState) -> None:
    from . import app

    if text := _selected_text(state):
        app.copy_to_clipboard(text)
        state.selection_notice = f"Copied {len(text)} chars"


def _screen_to_transcript_cell(state: ScreenState, y: int, x: int) -> tuple[int, int] | None:
    if not state.transcript_window_rows or not state.transcript_rendered_lines:
        return None
    valid = [idx for idx in state.transcript_window_rows if idx is not None]
    if not valid:
        return None
    max_col = max(0, state.transcript_content_cols - 1)
    col, rel_y = max(0, min(x, max_col)), y - state.transcript_top_row
    if rel_y < 0:
        return (valid[0], 0)
    if rel_y >= len(state.transcript_window_rows):
        return (valid[-1], max_col)
    line_idx = state.transcript_window_rows[rel_y]
    return (valid[0] if line_idx is None else line_idx, col)


def _sync_transcript_selection_after_scroll(state: ScreenState, y: int, x: int) -> None:
    from .stream_renderer import _stream_window_rows

    if state.transcript_selection is None or state.transcript_view_height <= 0:
        return
    state.transcript_window_rows = _stream_window_rows(
        state.transcript_total_lines, state.transcript_scroll_offset, state.transcript_view_height
    )
    if (t_cell := _screen_to_transcript_cell(state, y, x)) is not None:
        state.transcript_selection.focus = t_cell


def _selection_autoscroll_delta(state: ScreenState, y: int) -> int:
    if state.transcript_view_height <= 0:
        return 0
    top, bottom = state.transcript_top_row, state.transcript_top_row + state.transcript_view_height - 1
    if y <= top:
        return 2 if y < top else 1
    return (-2 if y > bottom else -1) if y >= bottom else 0


def _tick_selection_autoscroll(args: TtyAppArgs, state: ScreenState, now: float) -> bool:
    if (
        not state.selection_dragging
        or state.transcript_selection is None
        or state.selection_drag_pos is None
        or state.transcript_view_height <= 0
        or now - state.selection_autoscroll_at < 0.06
    ):
        return False
    y, x = state.selection_drag_pos
    delta = _selection_autoscroll_delta(state, y)
    if delta and _scroll_transcript_state(args, state, delta):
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
    state.frame_renderer.selection = state.frame_renderer.row_highlights = None
    state.transcript_selection = state.selection_drag_pos = state.selection_notice = None
    state.selection_dragging = False


def _scrollbar_offset_from_y(
    sb_top: int, sb_height: int, thumb_height: int, drag_offset: int, max_offset: int, y: int
) -> int:
    track_span = max(0, sb_height - thumb_height)
    if max_offset <= 0 or track_span <= 0:
        return 0
    return round((1.0 - max(0, min(track_span, (y - sb_top) - drag_offset)) / track_span) * max_offset)


def _apply_scrollbar_y(state: ScreenState, sb_top: int, sb_height: int, thumb_height: int, y: int) -> None:
    max_offset = max(0, state.transcript_total_lines - state.transcript_view_height)
    new_offset = _scrollbar_offset_from_y(sb_top, sb_height, thumb_height, state.scrollbar_drag_offset, max_offset, y)
    state.transcript_scroll_offset = new_offset
    state.user_scrolled_away = new_offset > 0


def _handle_scrollbar_mouse_event(state: ScreenState, event: MouseEvent, rerender: Callable[[], None]) -> bool:
    rect = state.scrollbar_rect
    if state.scrollbar_dragging:
        if rect is not None and event.action in ("drag", "release"):
            _apply_scrollbar_y(state, rect[1], rect[2], rect[4], event.y)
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
    state.selection_dragging, state.selection_drag_pos = False, None
    rel_y = event.y - sb_top
    if thumb_top <= rel_y < thumb_top + thumb_height:
        state.scrollbar_drag_offset = rel_y - thumb_top
    else:
        state.scrollbar_drag_offset = thumb_height // 2
        _apply_scrollbar_y(state, sb_top, sb_height, thumb_height, event.y)
    state.scrollbar_dragging = True
    rerender()
    return True


def _handle_selection_event(
    state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None], args: TtyAppArgs | None = None
) -> bool:
    from . import app
    from .events import _is_copy_shortcut

    renderer = state.frame_renderer
    if isinstance(event, MouseEvent):
        if _handle_scrollbar_mouse_event(state, event, rerender):
            return True
        cell = (event.y, event.x)
        if event.action == "press":
            in_tr = (
                bool(state.transcript_window_rows)
                and state.transcript_top_row <= event.y < state.transcript_top_row + len(state.transcript_window_rows)
                and 0 <= event.x < state.transcript_content_cols
            )
            t_cell = _screen_to_transcript_cell(state, event.y, event.x) if in_tr else None
            state.transcript_selection = Selection(anchor=t_cell, focus=t_cell) if t_cell is not None else None
            renderer.selection = None if t_cell is not None else Selection(anchor=cell, focus=cell)
            renderer.row_highlights = state.selection_drag_pos = state.selection_notice = None
            state.selection_dragging = True
        elif state.selection_dragging and state.transcript_selection is not None:
            if event.action == "drag":
                state.selection_drag_pos = cell
                delta = _selection_autoscroll_delta(state, event.y)
                if delta and _scroll_transcript_state(args, state, delta):
                    state.selection_autoscroll_at = app._ui_clock()
                    _sync_transcript_selection_after_scroll(state, event.y, event.x)
                elif (t_cell := _screen_to_transcript_cell(state, event.y, event.x)) is not None:
                    state.transcript_selection.focus = t_cell
            elif event.action == "release":
                if (t_cell := _screen_to_transcript_cell(state, event.y, event.x)) is not None:
                    state.transcript_selection.focus = t_cell
                state.selection_dragging, state.selection_drag_pos = False, None
                if state.transcript_selection.is_empty:
                    state.transcript_selection = renderer.row_highlights = None
                    if t_cell is not None:
                        if trace_id := state.subagent_row_traces.get(event.y):
                            if state.sidebar_mode == "closed":
                                state.sidebar_mode = "open"
                            state.agent_panel_selected_id, state.agent_panel_detail_scroll = trace_id, 0
                        elif (group_id := state.activity_header_rows.get(event.y)) is not None:
                            _toggle_activity_group(state, group_id, event.y)
                        elif (stage_key := state.thinking_stage_rows.get(event.y)) is not None:
                            _toggle_thinking_stage(state, stage_key, event.y)
        elif state.selection_dragging and renderer.selection is not None:
            renderer.selection.focus = cell
            if event.action == "drag":
                state.selection_drag_pos = cell
            elif event.action == "release":
                state.selection_dragging, state.selection_drag_pos = False, None
                if renderer.selection.is_empty:
                    renderer.selection = None
                    if state.agent_panel_start_col is not None and event.x >= state.agent_panel_start_col:
                        action = state.agent_panel_actions.get(event.y)
                        if action and action[0] == "page":
                            state.agent_panel_offset = action[1]
                        elif action and action[0] in {"detail", "back"}:
                            state.agent_panel_selected_id, state.agent_panel_detail_scroll = action[1], 0
                        elif action and action[0] == "scroll":
                            state.agent_panel_detail_scroll += action[1]
                    elif (group_id := state.activity_header_rows.get(event.y)) is not None:
                        _toggle_activity_group(state, group_id, event.y)
                    elif (stage_key := state.thinking_stage_rows.get(event.y)) is not None:
                        _toggle_thinking_stage(state, stage_key, event.y)
                    elif args is not None and (
                        composer_act := next(
                            (act for r, x0, x1, act in state.composer_actions if r == event.y and x0 <= event.x < x1),
                            None,
                        )
                    ):
                        app._handle_composer_action(args, state, composer_act, rerender)
        rerender()
        return True
    has_sel = (state.transcript_selection is not None and not state.transcript_selection.is_empty) or (
        renderer.selection is not None and not renderer.selection.is_empty
    )
    if not has_sel and state.selection_notice is None:
        return False
    if isinstance(event, WheelEvent) and state.transcript_selection is not None:
        return False
    if _is_copy_shortcut(event) and has_sel:
        _copy_selection(state)
        state.selection_dragging = False
        rerender()
        return True
    consumed = isinstance(event, KeyEvent) and event.name == "escape" and has_sel
    _clear_selection_state(state)
    rerender()
    return consumed


def _project_transcript_highlights(
    state: ScreenState, window_rows: list[int | None], total: int, header_height: int
) -> None:
    sel = state.transcript_selection
    if sel is None or sel.is_empty or total <= 0:
        state.frame_renderer.row_highlights = None
        return
    max_line, max_col = total - 1, max(0, state.transcript_content_cols - 1)
    clamp = lambda p: (max(0, min(p[0], max_line)), max(0, min(p[1], max_col)))  # noqa: E731
    state.transcript_selection = Selection(anchor=clamp(sel.anchor), focus=clamp(sel.focus))
    highlights: dict[int, tuple[int, int]] = {}
    for row_idx, line_idx in enumerate(window_rows):
        if line_idx is not None and (span := state.transcript_selection.columns_for_row(line_idx)) is not None:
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


def _toggle_thinking_stage(state: ScreenState, stage_key: tuple[int, int], row: int | None = None) -> None:
    if stage_key in state.expanded_thinking_stages:
        state.expanded_thinking_stages.discard(stage_key)
    else:
        state.expanded_thinking_stages.add(stage_key)
    state.thinking_stage_anchor = (stage_key, row) if row is not None else None
