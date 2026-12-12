"""Render the streaming terminal UI and its virtual transcript viewport."""

from __future__ import annotations

import os
from collections.abc import Iterator
from copy import deepcopy
from functools import lru_cache
from itertools import groupby
from pathlib import Path

from pepsicode.agents.status import SUBAGENT_TOOLS, extract_trace_id, is_agent_active
from pepsicode.branding import terminal_mark
from pepsicode.core.session import SessionMetadata
from pepsicode.llm.assistant_text import parse_assistant_text
from pepsicode.llm.model_settings import model_display_name
from pepsicode.tui.agent_panel import panel_width, render_agent_panel, render_agent_strip
from pepsicode.tui.chrome import (
    BOLD,
    BORDER,
    BRAND_LIME,
    BRAND_LIME_DIM,
    BRIGHT_RED,
    BRIGHT_WHITE,
    CYAN,
    DIM,
    HIGHLIGHT_BG,
    ICON_DOT,
    ITALIC,
    PLAN_ACCENT,
    RESET,
    SUBTLE,
    SURFACE_BG,
    TEXT,
    TEXT_FAINT,
    YELLOW,
    center_box_frame,
    pad_plain,
    paint_row,
    render_box,
    render_divider,
    render_permission_prompt,
    render_progress_bar,
    render_slash_menu,
    spinner_char,
    string_display_width,
    truncate_path_middle,
    truncate_plain,
    wrap_text,
)
from pepsicode.tui.command_picker import render_command_picker
from pepsicode.tui.idle_sharks import can_render
from pepsicode.tui.input import render_input_prompt, render_multiline_input
from pepsicode.tui.provider_wizard import render_provider_wizard
from pepsicode.tui.settings_picker import render_settings_picker
from pepsicode.tui.transcript import _render_user_card, render_tool_activity
from pepsicode.tui.types import TranscriptEntry
from pepsicode.usage import usage_snapshot
from pepsicode.version import DISPLAY_VERSION

from . import app
from .commands import _get_visible_commands
from .selection import _project_transcript_highlights, _toggle_activity_group
from .state import ScreenState, TtyAppArgs, _flush_stream_fragments, _stream_entry, _StreamLayout


def _get_stream_max_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    """Compute max scroll offset using the stream renderer's actual line counts."""
    if state.transcript_view_height > 0:
        return max(0, state.transcript_total_lines - state.transcript_view_height)
    _, rows = app._get_terminal_size()
    rows = max(10, rows)
    # Reserve space for input (2 lines), slash menu if visible, separator, footer
    input_height = 2
    visible_commands = _get_visible_commands(state.input, args.cwd)
    if visible_commands and state.input:
        input_height += len(visible_commands) + 3
    reserved = input_height + 3
    transcript_height = max(1, rows - reserved)
    return max(0, state.transcript_total_lines - transcript_height)


def _truncate_frame_lines(lines: list[str], cols: int, rows: int) -> list[str]:
    visible = lines[: max(1, rows)]
    return [truncate_plain(line, max(1, cols)) for line in visible]


def _visible_width(text: str) -> int:
    return string_display_width(text)


def _pad_visible(text: str, cols: int) -> str:
    return pad_plain(text, cols)


def _center_line(text: str, cols: int) -> str:
    pad = max(0, (cols - string_display_width(text)) // 2)
    return " " * pad + text


def _paint_line(text: str, cols: int, bg: str) -> str:
    painted = text.replace(RESET, RESET + bg) if RESET else text
    return bg + pad_plain(truncate_plain(painted, cols), cols) + RESET


def _black_line(text: str, cols: int) -> str:
    return _paint_line(text, cols, "\u001b[48;5;16m")


def _left_rule_block(lines: list[str], cols: int, color: str, fill: str | None = None) -> list[str]:
    width = max(1, cols - 4)
    result: list[str] = []
    for raw in lines or [""]:
        text = truncate_plain(raw, width)
        if fill:
            result.append(f"{color}|{RESET}{fill} {truncate_plain(pad_plain(text, width), width)} {RESET}")
        else:
            result.append(f"{color}|{RESET} {text}")
    return result


def _render_home_input_card(state: ScreenState, model: str, provider: str, cols: int) -> list[str]:
    """Claude-style: clean input without card background."""
    offset = max(0, min(state.cursor_offset, len(state.input)))
    before = state.input[:offset]
    current = state.input[offset] if offset < len(state.input) else " "
    after = state.input[offset + 1 :]
    placeholder = f"{DIM}Ask anything...{RESET}" if not state.input else ""
    prompt = f"{before}{HIGHLIGHT_BG}{BRIGHT_WHITE}{current}{RESET}{after}{placeholder}"
    return [
        f"  {app.ACCENT}>{RESET} {prompt}",
        f"  {SUBTLE}{model}{RESET}",
    ]


def _style_path(raw_path: str, max_width: int, leaf_color: str = TEXT) -> str:
    display_path = truncate_path_middle(raw_path, max(1, max_width))
    sep_idx = max(display_path.rfind("/"), display_path.rfind("\\"))
    if sep_idx >= 0 and sep_idx + 1 < len(display_path):
        parent = display_path[: sep_idx + 1]
        leaf = display_path[sep_idx + 1 :]
        return f"{SUBTLE}{parent}{RESET}{leaf_color}{leaf}{RESET}"
    return f"{leaf_color}{display_path}{RESET}"


_HOME_WORDMARK: tuple[tuple[str, str], ...] = (
    ("█▀▀█ █▀▀ █▀▀█ █▀▀ ▀█▀", "█▀▀ █▀▀█ █▀▀▄ █▀▀"),
    ("█▄▄█ █▀▀ █▄▄█ ▀▀█  █ ", "█   █  █ █  █ █▀▀"),
    ("▀    ▀▀▀ ▀    ▀▀▀ ▀▀▀", "▀▀▀ ▀▀▀▀ ▀▀▀  ▀▀▀"),
)


def _render_home_brand(
    cols: int, rows: int, model: str = "", effort: str = "", folder: str = "", cwd: str = ""
) -> list[str]:
    """Render the PepsiCode logo mark and ASCII wordmark hero above session metadata."""
    if rows >= 16 and cols >= 54:
        dir_text = (
            _style_path(cwd, max(12, cols - 10), leaf_color=CYAN)
            if cwd
            else (f"{CYAN}{folder}{RESET}" if folder else "")
        )
        wordmark_lines = [
            f"{BRIGHT_WHITE}{BOLD}{left}{RESET}  {BRAND_LIME}{BOLD}{right}{RESET}" for left, right in _HOME_WORDMARK
        ]
        subtitle = f"{SUBTLE}{DISPLAY_VERSION} · 本地终端编程代理{RESET}"
        mark = terminal_mark()
        hero = [f"{BRAND_LIME}{left}{RESET}   {right}" for left, right in zip(mark, wordmark_lines)]
        hero.append(subtitle)
        hero.append("")
        hero.append(
            (f"{TEXT_FAINT}模型{RESET}  {TEXT}{model}{RESET}" + (f"  {SUBTLE}· {effort}{RESET}" if effort else ""))
            if model
            else f"{TEXT_FAINT}终端编程搭档{RESET}"
        )
        if dir_text:
            hero.append(f"{TEXT_FAINT}目录{RESET}  {dir_text}")
        return hero

    lines = [f"{BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}  {SUBTLE}{DISPLAY_VERSION}{RESET}"]
    if rows >= 10:
        lines.append(f"{SUBTLE}本地终端编程代理{RESET}")
    return lines


def _permission_mode_label(args: TtyAppArgs) -> str:
    permissions = getattr(args, "permissions", None)
    mode = getattr(getattr(permissions, "access_mode", None), "value", "auto")
    risk = " 高风险" if mode in {"full_access", "trust_commands"} else ""
    plan = getattr(permissions, "is_plan_mode", False)
    color = YELLOW if mode in {"trust_commands", "full_access"} else SUBTLE
    label_color = app.BRIGHT_CYAN if plan else app.ACCENT
    return f"{label_color}{BOLD}{'PLAN ' if plan else 'BUILD'}{RESET} {color}{mode}{risk}{RESET}"


def _composer_border_color(args: TtyAppArgs, state: ScreenState) -> str:
    permissions = getattr(args, "permissions", None)
    if getattr(state, "is_busy", False):
        return BRAND_LIME_DIM
    if getattr(permissions, "is_plan_mode", False):
        return PLAN_ACCENT
    mode = getattr(getattr(permissions, "access_mode", None), "value", "auto")
    if mode in {"full_access", "trust_commands"}:
        return YELLOW
    return BORDER


_BUSY_SPINNER_INTERVAL = 0.1


def _busy_phase_label(state: ScreenState) -> str:
    """Return ``Thinking…`` while reasoning/awaiting model output, or ``Working…`` while streaming text or running tools."""
    if getattr(state, "thinking_entry_id", None) is not None:
        return "Thinking…"
    if (
        getattr(state, "active_tool", None) is not None
        or getattr(state, "active_tool_count", 0) > 0
        or getattr(state, "streaming_entry_id", None) is not None
    ):
        return "Working…"
    return "Thinking…"


def _tick_busy_spinner(state: ScreenState, now: float) -> bool:
    """Advance the busy spinner frame on a fixed timer independent of token output."""
    if not state.is_busy or state.pending_approval is not None:
        return False
    if state._spinner_last_tick_at > 0.0 and now - state._spinner_last_tick_at < _BUSY_SPINNER_INTERVAL:
        return False
    state._spinner_last_tick_at = now
    state._animation_frame += 1
    return True


def _render_composer_block(
    args: TtyAppArgs,
    state: ScreenState,
    cols: int,
    rows: int,
    block_width: int,
    *,
    busy_hints: bool = False,
) -> list[str]:
    """Render the shared composer box (with compact hairline fallback on tiny terminals)."""
    use_box = rows >= 11 and cols >= 36 and block_width >= 20
    prompt_width = max(4, block_width - 4) if use_box else block_width
    state.composer_prompt_width = prompt_width
    pending_image_count = len(getattr(state, "pending_images", []))
    is_busy = getattr(state, "is_busy", False)
    spin = spinner_char(getattr(state, "_animation_frame", 0))
    phase_label = _busy_phase_label(state) if is_busy else ""

    if use_box:
        max_input_lines = max(1, min(6, (rows - 6) // 3))
        prompt_lines, state.composer_scroll_row, cursor_row, total_rows = render_multiline_input(
            state.input,
            state.cursor_offset,
            width=prompt_width,
            max_lines=max_input_lines,
            scroll_row=state.composer_scroll_row,
        )
        body = list(prompt_lines)
        if pending_image_count:
            body.append(f" {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")
        top_title = f"{BRAND_LIME}{spin}{RESET} {YELLOW}{BOLD}{phase_label}{RESET}" if is_busy else ""
        if is_busy:
            top_right = f"{SUBTLE}Ctrl+C stop{RESET}"
        elif total_rows > len(prompt_lines):
            top_right = f"{SUBTLE}第 {cursor_row + 1}/{total_rows} 行{RESET}"
        else:
            top_right = ""
        lines = render_box(
            body,
            block_width,
            title=top_title,
            right_title=top_right,
            border_color=_composer_border_color(args, state),
        )
        if busy_hints and is_busy:
            queued = len(getattr(state, "pending_inputs", []))
            lines.append(
                f"{SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}"
            )
        return lines

    state.composer_scroll_row = 0
    prompt_line = render_input_prompt(state.input, state.cursor_offset, width=prompt_width)
    lines = [f"{BORDER}{'─' * block_width}{RESET}", prompt_line]
    if pending_image_count:
        lines.append(f"  {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")
    if busy_hints and is_busy:
        lines.append(f"  {BRAND_LIME}{spin}{RESET} {YELLOW}{phase_label}{RESET}")
        queued = len(getattr(state, "pending_inputs", []))
        lines.append(f"  {SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}")
    return lines


def _screen_trace_view(state: ScreenState) -> dict | None:
    session = state.session
    state.trace_refresh_deferred = False
    if session is None:
        state.trace_cache_summary = None
        return None
    traces = session.agent_traces
    if not session._tree_lock.acquire(blocking=False):
        # Session writes hold this lock through disk I/O. Keep painting the
        # last consistent trace until the writer has released it.
        state.trace_refresh_deferred = True
        cached = state.trace_cache_view
        if state.trace_cache_key and state.trace_cache_key[0] == session.session_id and cached:
            return cached if cached["records"] or cached["persistence_error"] else None
        state.trace_cache_summary = None
        return None
    try:
        control = session.task_control
        if not (traces.has_records() or traces.persistence_error or control.get("orchestration")):
            state.trace_cache_key = None
            state.trace_cache_view = None
            state.trace_cache_summary = None
            state.agent_panel_selected_id = None
            state.agent_panel_detail_scroll = 0
            return None
        key = (
            session.session_id,
            id(traces),
            traces.sequence,
            traces.persistence_error,
            (session.tree or {}).get("leaf_id"),
            control.get("task"),
            control.get("questions"),
            (control.get("orchestration") or {}).get("work"),
            (session.execution_state or {}).get("unknown_trace_ids"),
        )
        if state.trace_cache_key != key:
            view = app.session_trace_view(session, limit=128, live_first=True)
            state.trace_cache_view = view
            state.trace_cache_key = deepcopy(key)
            # The status line uses recent activity order while the sidebar
            # keeps executing workers visible ahead of completed ones.
            recent = sorted(view["records"], key=lambda row: (not row["historical"], row["started_at"]), reverse=True)
            agent = next((row for row in recent[:4] if not row["historical"] and row["activities"]), None)
            state.trace_cache_summary = f"{agent['name']} ? {agent['activities'][-1]['summary']}" if agent else None
        if selected := state.agent_panel_selected_id:
            detail_key = (state.trace_cache_key, selected)
            if state.agent_panel_detail_key != detail_key:
                detail = app.session_trace_view(session, trace_id=selected)
                state.agent_panel_detail_view = detail
                state.agent_panel_detail_key = detail_key
                if not detail["records"]:
                    state.agent_panel_selected_id = None
                    state.agent_panel_detail_scroll = 0
    finally:
        session._tree_lock.release()
    view = state.trace_cache_view
    return view if view and (view["records"] or view["persistence_error"]) else None


def _active_subagent_summary(state: ScreenState) -> str | None:
    if state.is_busy and state.session and state.session.agent_traces.has_records():
        return state.trace_cache_summary
    return None


def _composer_status_lines(
    args: TtyAppArgs,
    state: ScreenState,
    model: str,
    cols: int,
    *,
    show_context_meta: bool = True,
) -> list[str]:
    """Keep the active mode prominent and avoid duplicating top-bar metadata."""
    width = max(1, cols - 4)
    mode = _permission_mode_label(args)
    subagent = _active_subagent_summary(state)
    hint = "Tab 切换"

    if not show_context_meta:
        if state.exit_requested_at is not None:
            return ["  " + truncate_plain(f"{YELLOW}Press Ctrl+C again to exit{RESET}", width)]
        left_base = mode + (f" {SUBTLE}· {subagent}{RESET}" if subagent else "")
        left_with_hint = f"{left_base} {SUBTLE}· {hint}{RESET}" if not state.is_busy else left_base

        if state.selection_notice:
            right = f"{app.ACCENT}{truncate_plain(state.selection_notice, width)}{RESET}"
        else:
            usage_budget = max(18, width - string_display_width(mode) - 2)
            right = app._render_usage_status(args, state, usage_budget)
            if not right and not state.is_busy and not state.transcript:
                multiline_hint = "Shift+Enter / Alt+Enter 换行"
                if string_display_width(left_with_hint) + 2 + string_display_width(multiline_hint) <= width:
                    right = f"{TEXT_FAINT}{multiline_hint}{RESET}"

        for candidate_left in (left_with_hint, left_base):
            right_w = string_display_width(right) if right else 0
            need = string_display_width(candidate_left) + (2 + right_w if right else 0)
            if need <= width:
                if not right:
                    return ["  " + truncate_plain(candidate_left, width)]
                gap = width - string_display_width(candidate_left) - right_w
                return ["  " + truncate_plain(f"{candidate_left}{' ' * gap}{right}", width)]

        if right:
            fallback_left = left_with_hint if string_display_width(left_with_hint) <= width else left_base
            return [
                "  " + truncate_plain(fallback_left, width),
                "  " + truncate_plain(right, width),
            ]
        return ["  " + truncate_plain(left_base, width)]

    remaining = width - string_display_width(mode) - 3
    first = mode
    if remaining > 0:
        first += f" {SUBTLE}· {truncate_plain(model, remaining)}{RESET}"
    if subagent:
        first += f" {SUBTLE}· {subagent}{RESET}"
    if not state.is_busy and string_display_width(first) + string_display_width(hint) + 3 <= width:
        first += f" {SUBTLE}· {hint}{RESET}"

    if state.exit_requested_at is not None:
        second = f"{YELLOW}Press Ctrl+C again to exit{RESET}"
    elif state.selection_notice:
        second = f"{app.ACCENT}{truncate_plain(state.selection_notice, width)}{RESET}"
    else:
        raw_path = str(args.cwd)
        if string_display_width(raw_path) > width // 2:
            raw_path = Path(args.cwd).name or raw_path
        path_styled = _style_path(raw_path, width, leaf_color=TEXT)
        path_w = string_display_width(path_styled)
        free = width - path_w - 2
        second = path_styled
        if free >= 18:
            usage = app._render_usage_status(args, state, free)
            if usage:
                second += " " * max(2, width - path_w - string_display_width(usage)) + usage
    return ["  " + truncate_plain(first, width), "  " + truncate_plain(second, width)]


def _home_sharks_enabled(args: TtyAppArgs, state: ScreenState) -> bool:
    return (
        os.environ.get("PEPSI_CODE_SHARKS", "1").lower() not in {"0", "false", "off"}
        and not state.transcript
        and not state.is_busy
        and not any(message.get("role") == "user" for message in getattr(args, "messages", []))
        and not state.input.lstrip().startswith("/")
        and state.pending_approval is None
        and state.provider_wizard is None
        and state.command_picker is None
        and state.settings_picker is None
        and state.resume_picker_sessions is None
        and state.exit_requested_at is None
    )


def _home_sharks_animating(args: TtyAppArgs, state: ScreenState) -> bool:
    return (
        state.home_sharks_visible
        and _home_sharks_enabled(args, state)
        and not state.selection_dragging
        and getattr(state.frame_renderer, "selection", None) is None
    )


def _home_sharks_tick_due(args: TtyAppArgs, state: ScreenState, now: float) -> bool:
    return _home_sharks_animating(args, state) and state.home_sharks.due(now)


def _render_home_screen(args: TtyAppArgs, state: ScreenState, cols: int, rows: int) -> None:
    """Fill the viewport with welcome content above a bottom-anchored composer."""
    runtime = args.runtime or {}
    model_name = model_display_name(runtime) if runtime else "unknown"
    effort = runtime.get("reasoningEffort", "default")
    model = f"{model_name} · {effort}"
    folder_name = Path(args.cwd).name or str(args.cwd)
    visible_commands = _get_visible_commands(state.input, args.cwd)
    block_width = max(4, cols - 4)
    margin = "  "
    hero_has_meta = rows >= 16 and cols >= 54
    content = _render_home_brand(cols, rows, model=model_name, effort=effort, folder=folder_name, cwd=str(args.cwd))
    if rows < 10:
        content = content[:1]
    if rows >= 20 and not state.input.startswith("/"):
        content += [
            "",
            f"{BRIGHT_WHITE}{BOLD}快速开始{RESET}  {SUBTLE}输入需求，或使用常用命令{RESET}",
            f"{BRAND_LIME}·{RESET} {TEXT}/provider{RESET} {SUBTLE}配置模型{RESET}  {BRAND_LIME}·{RESET} {TEXT}/resume{RESET} {SUBTLE}继续对话{RESET}  {BRAND_LIME}·{RESET} {TEXT}/help{RESET} {SUBTLE}全部命令{RESET}",
        ]
    composer = _render_composer_block(args, state, cols, rows, block_width)
    status_lines = _composer_status_lines(args, state, model, cols, show_context_meta=not hero_has_meta)
    menu: list[str] = []
    if visible_commands and state.input:
        # Expand upward so opening/filtering the menu does not move the input.
        menu = render_slash_menu(
            visible_commands,
            min(state.selected_slash_index, len(visible_commands) - 1),
            max_rows=max(1, min(10, rows - len(composer) - len(status_lines))),
            width=block_width,
        ).splitlines()
    welcome_height = max(0, rows - len(composer) - len(menu) - len(status_lines))
    frame = [margin + line for line in content[:welcome_height]]
    frame += [""] * (welcome_height - len(frame))
    frame += [margin + line for line in menu + composer]
    frame += status_lines
    frame = _truncate_frame_lines(frame, cols, rows)
    state.scrollbar_rect = None
    state.transcript_window_rows = []
    state.transcript_rendered_lines = []
    state.transcript_selection = None
    state.frame_renderer.row_highlights = None
    state.home_sharks_visible = False
    protected = set(range(welcome_height, rows))
    state.home_foreground = (frame, cols, rows, protected)
    _draw_home_foreground(state, animate=_home_sharks_enabled(args, state))


def _draw_home_foreground(state: ScreenState, *, animate: bool = True) -> None:
    if state.home_foreground is None:
        return
    frame, cols, rows, protected = state.home_foreground
    # FrameRenderer reserves the final column to prevent terminal autowrap.
    ocean_width = max(1, cols - 1)
    if animate and can_render(ocean_width, rows):
        now = app._ui_clock()
        if state.selection_dragging or getattr(state.frame_renderer, "selection", None) is not None:
            now = state.home_sharks.last_frame_at if state.home_sharks.last_frame_at is not None else now
        frame = state.home_sharks.compose(frame, ocean_width, rows, now, protected)
        state.home_sharks_visible = True
    state.frame_renderer.draw(frame, cols, rows)


def _render_usage_status(args: TtyAppArgs, state: ScreenState, width: int) -> str:
    manager = getattr(args, "context_manager", None)
    messages = getattr(args, "messages", [])
    has_user_turn = any(m.get("role") == "user" for m in messages) or any(
        entry.kind == "user" for entry in state.transcript
    )
    has_actual_tokens = manager is not None and (
        getattr(manager, "actual_input_tokens", 0) > 0 or getattr(manager, "actual_output_tokens", 0) > 0
    )
    if state.latest_usage is None and not state.is_busy and not has_user_turn and not has_actual_tokens:
        return ""
    key = (id(state.latest_usage),)
    if manager is not None:
        key += (
            len(manager.messages if state.is_busy else messages),
            id(manager.messages if state.is_busy else messages),
            manager.actual_input_tokens,
            manager.actual_output_tokens,
            manager.context_window,
            manager.context_window_is_estimate,
        )
    # Streaming text repaints at 30fps; only rescan the context when its
    # messages, provider counts, or model capacity actually change.
    if state.usage_stats is None or state.usage_stats_key != key:
        if manager is not None and not state.is_busy:
            manager.messages = list(messages)
        state.usage_stats = usage_snapshot(manager, state.latest_usage)
        state.usage_stats_key = key
    snapshot = state.usage_stats
    rate = snapshot.get("cache_hit_percentage")
    context = snapshot.get("context")

    parts: list[str] = []
    if rate is not None:
        cache_txt = f"缓存命中 {rate:.1f}%"
        if snapshot.get("cache_read") is not None and snapshot.get("input_total") is not None:
            cache_txt += f"（{snapshot['cache_read']:,}/{snapshot['input_total']:,}）"
        parts.append(cache_txt)
    if context and context.get("max_tokens"):
        prefix = "约" if context.get("is_estimate") or context.get("window_is_estimate") else ""
        parts.append(f"上下文 {prefix}{context['usage_percentage']:.1f}%")
    if not parts:
        return ""

    label = " · ".join(parts)
    if string_display_width(label) > width:
        compact_parts: list[str] = []
        if rate is not None:
            compact_parts.append(f"Cache {rate:.0f}%")
        if context and context.get("max_tokens"):
            estimated = "~" if context["is_estimate"] or context["window_is_estimate"] else ""
            compact_parts.append(f"Ctx {estimated}{context['usage_percentage']:.0f}%")
        return f"{SUBTLE}{truncate_plain(' · '.join(compact_parts), width)}{RESET}"
    styled = f"{SUBTLE}{label}{RESET}"
    if context and context.get("max_tokens") and string_display_width(label) + 8 <= width:
        bar = render_progress_bar(context["usage_percentage"], width=6)
        styled = f"{styled}  {bar}"
    return truncate_plain(styled, width)


def _render_resume_picker_lines(
    sessions: list[SessionMetadata],
    selected_index: int,
    cols: int,
    rows: int,
) -> list[str]:
    width = min(max(8, cols - 2), 84)
    compact = rows < 12 or width < 32
    content_w = max(4, width - 4) if width >= 10 else width
    header_rows: list[str] = []
    if not compact:
        header_rows = [
            f"{SUBTLE}选择一个本地保存的会话继续，或按 d 删除旧会话{RESET}",
            render_divider(content_w),
        ]
    overhead = (2 if width >= 10 else 0) + len(header_rows)
    visible_rows = max(1, (rows - overhead) // 2)
    selected_index = max(0, min(selected_index, len(sessions) - 1))
    start = max(0, min(selected_index - visible_rows // 2, max(0, len(sessions) - visible_rows)))
    end = min(len(sessions), start + visible_rows)

    body = list(header_rows)
    for index in range(start, end):
        session = sessions[index]
        selected = index == selected_index
        updated = app.time.strftime("%Y-%m-%d %H:%M", app.time.localtime(session.updated_at))
        first = " ".join("".join(c if c.isprintable() else " " for c in session.first_message).split())
        title_budget = max(4, content_w - 2)
        title = truncate_plain(first or "（待恢复的会话状态）", title_budget)
        if selected:
            row_txt = f"{app.ACCENT}{BOLD}>{RESET} {BRIGHT_WHITE}{BOLD}{title}{RESET}"
            body.append(paint_row(truncate_plain(row_txt, content_w), content_w, HIGHLIGHT_BG))
        else:
            body.append(f"  {TEXT}{title}{RESET}")
        body.append(f"  {SUBTLE}{updated} · {session.message_count} 条消息{RESET}")

    counter = f"{selected_index + 1}/{len(sessions)}" if sessions else "0/0"
    boxed = render_box(
        body,
        width,
        title=f"{BRAND_LIME}◆ {BOLD}选择要继续的对话{RESET}",
        right_title=f"{SUBTLE}{counter}{RESET}",
        footer=f"{SUBTLE}↑/↓ 选择 · Enter 继续 · d 删除 · Esc 取消{RESET}",
        border_color=BORDER,
    )
    if len(boxed) > rows:
        return [truncate_plain(line, max(1, cols - 1)) for line in boxed[:rows]]
    return center_box_frame(boxed, cols, rows)


def _render_stream_input(state: ScreenState, cols: int, visible_commands: list | None = None) -> list[str]:
    """Render the stream input prompt line with optional image, slash, and busy hints."""
    prompt = " " + render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 2))

    lines = [prompt]
    pending_image_count = len(getattr(state, "pending_images", []))
    if pending_image_count:
        lines.append(f"  {CYAN}[图片 ×{pending_image_count}]{RESET} {SUBTLE}· Ctrl+G 删除最近一张{RESET}")

    # Slash command hints
    if visible_commands:
        if state.input == "/":
            lines.append(f"  {SUBTLE}Type to filter, arrows to navigate, Tab to autocomplete{RESET}")
        elif state.input.startswith("/"):
            count = len(visible_commands)
            lines.append(f"  {SUBTLE}{count} matching command{'s' if count != 1 else ''}{RESET}")

    # Status / thinking indicator
    if getattr(state, "is_busy", False):
        spin = spinner_char(getattr(state, "_animation_frame", 0))
        lines.append(f"  {BRAND_LIME}{spin}{RESET} {YELLOW}{_busy_phase_label(state)}{RESET}")
        queued = len(getattr(state, "pending_inputs", []))
        lines.append(f"  {SUBTLE}Enter: steer · Alt+Enter or /queue: follow-up · {queued} queued · Ctrl+C: stop{RESET}")
    return lines


def _render_stream_transcript(
    entries: list[TranscriptEntry], scroll_offset: int, height: int, cols: int
) -> tuple[list[str], int]:
    """Claude-style: simple left rules, no backgrounds.

    Returns (visible_window_lines, total_rendered_lines).
    """
    if not entries:
        return ([f"{SUBTLE}Type a message to get started.{RESET}"][:height], 0)
    rendered = app._build_stream_transcript_lines(entries, cols)
    return (_window_stream_transcript(rendered, scroll_offset, height), len(rendered))


def _finished_activity_groups(
    entries: list[TranscriptEntry], streaming_entry_id: int | None = None
) -> dict[int, list[TranscriptEntry]]:
    """Runs of progress/thinking/tool entries whose turn has already produced its answer.

    Keyed by the first entry id of each run, in transcript order. A run that is
    still streaming or has a tool running stays open so live work is visible.
    """
    groups: dict[int, list[TranscriptEntry]] = {}
    run: list[TranscriptEntry] = []
    for entry in entries:
        if entry.kind in ("progress", "thinking", "tool"):
            run.append(entry)
            continue
        answered = entry.kind == "assistant" and entry.id != streaming_entry_id
        if run and answered and all(item.status != "running" for item in run):
            groups[run[0].id] = run
        run = []
    return groups


def _render_user_turn(entry: TranscriptEntry, cols: int) -> list[str]:
    width = max(8, cols - 1)
    return _render_user_card(entry.body, width, max(2, width - 5))


def _render_activity_header(group: list[TranscriptEntry], expanded: bool, cols: int) -> str:
    tools = sum(entry.kind == "tool" for entry in group)
    thoughts = len(group) - tools
    failed = sum(entry.status == "error" for entry in group)
    parts = []
    if tools:
        parts.append(f"{tools} tool{'s' if tools != 1 else ''}")
    if thoughts:
        parts.append(f"{thoughts} thought{'s' if thoughts != 1 else ''}")
    summary = f" {TEXT_FAINT}·{RESET} ".join(f"{SUBTLE}{part}{RESET}" for part in parts)
    if failed:
        summary += f" {TEXT_FAINT}·{RESET} {BRIGHT_RED}{failed} failed{RESET}"
    arrow = "▾" if expanded else "▸"
    hint = f"click/ctrl+o to {'collapse' if expanded else 'expand'}"
    line = f"  {BRAND_LIME}{arrow}{RESET} {BRIGHT_WHITE}{BOLD}Activity{RESET}  {summary}  {TEXT_FAINT}{hint}{RESET}"
    return truncate_plain(line, cols)


def _build_stream_transcript_lines(
    entries: list[TranscriptEntry],
    cols: int,
    *,
    expanded_groups: set[int] | frozenset[int] = frozenset(),
    streaming_entry_id: int | None = None,
    header_lines: dict[int, int] | None = None,
) -> list[str]:
    """Render the stream transcript; ``header_lines`` collects line index -> group id."""
    rendered: list[str] = []
    for group_id, _, block in _stream_transcript_blocks(entries, cols, expanded_groups, streaming_entry_id):
        if group_id is not None and header_lines is not None:
            header_lines[len(rendered)] = group_id
        rendered.extend(block)
    return rendered


def _layout_stream_transcript(
    state: ScreenState, cols: int, *, row_limit: int | None = None, allow_agent_links: bool = False
) -> _StreamLayout | None:
    layout = _StreamLayout()
    view = state.trace_cache_view
    session_id = state.session.session_id if state.session else None
    by_call: dict[str, str] = {}
    if allow_agent_links and view and view["session_id"] == session_id:
        for row in view["records"]:
            if row.get("parent_call_id"):
                by_call.setdefault(row["parent_call_id"], row["trace_id"])
    total = 0
    for group_id, entry, block in _stream_transcript_blocks(
        state.transcript, cols, state.expanded_activity_groups, state.streaming_entry_id, agent_hint=allow_agent_links
    ):
        if group_id is not None:
            layout.headers[total] = group_id
        if block:
            if allow_agent_links and entry is not None and entry.toolName in SUBAGENT_TOOLS:
                trace_id = entry.traceId or by_call.get(entry.callId or "")
                if not trace_id and entry.status != "running":
                    trace_id = extract_trace_id(entry.toolName or "", entry.body)
                if trace_id:
                    layout.subagent_rows[total] = trace_id
            total += len(block)
            if row_limit is not None and total > row_limit:
                return None
            layout.blocks.append(block)
            layout.ends.append(total)
    return layout


def _streaming_fence_overflows(state: ScreenState, height: int) -> bool:
    """A leading code fence occupies at least one row per source line at any width."""
    if state.streaming_entry_id is None:
        return False
    entry = _stream_entry(state, state.streaming_entry_id)
    if entry is None or entry.kind != "assistant":
        return False
    content, _ = parse_assistant_text(entry.body)
    if not content.startswith("```"):
        return False
    close = content.find("\n```")
    code_rows = content.count("\n", 0, close if close >= 0 else len(content)) + 1
    return code_rows > height


def _stream_transcript_blocks(
    entries: list[TranscriptEntry],
    cols: int,
    expanded_groups: set[int] | frozenset[int],
    streaming_entry_id: int | None,
    *,
    agent_hint: bool = False,
) -> Iterator[tuple[int | None, TranscriptEntry | None, list[str]]]:
    def is_activity(entry: TranscriptEntry) -> bool:
        return entry.kind in ("progress", "thinking", "tool")

    def entry_lines(entry: TranscriptEntry) -> list[str]:
        return _stream_entry_lines(entry, cols, streaming_entry_id, agent_hint=agent_hint)

    # Fold runs with one entry of lookahead. The full-width overflow probe can
    # then stop at one screen without walking all the later activity groups.
    run: list[TranscriptEntry] = []
    for activity, items in groupby(entries, key=is_activity):
        if activity:
            run = list(items)
            continue
        for entry in items:
            if run:
                answered = entry.kind == "assistant" and entry.id != streaming_entry_id
                if answered and all(item.status != "running" for item in run):
                    group_id = run[0].id
                    expanded = group_id in expanded_groups
                    yield group_id, None, [_render_activity_header(run, expanded, cols), ""]
                    for item in run:
                        if expanded:
                            yield None, item, entry_lines(item)
                        elif item.toolName in SUBAGENT_TOOLS:
                            yield None, item, entry_lines(item)[:1]
                else:
                    yield from ((None, item, entry_lines(item)) for item in run)
                run = []
            yield None, entry, entry_lines(entry)
    yield from ((None, item, entry_lines(item)) for item in run)


def _stream_entry_lines(
    entry: TranscriptEntry, cols: int, streaming_entry_id: int | None, *, agent_hint: bool = False
) -> list[str]:
    active = entry.id == streaming_entry_id or (entry.kind == "thinking" and entry.status == "running")
    render = _render_active_stream_entry if active else _render_cached_stream_entry
    return render(
        cols,
        entry.kind,
        entry.body,
        entry.toolName,
        entry.status,
        entry.collapsed,
        entry.collapsedSummary,
        entry.collapsePhase,
        entry.toolSummary,
        agent_hint and entry.toolName in SUBAGENT_TOOLS,
    )


def _render_stream_entry(
    cols: int,
    kind: str,
    body: str,
    tool_name: str | None,
    status: str | None,
    collapsed: bool,
    summary: str | None,
    phase: int | None,
    tool_summary: str | None,
    agent_hint: bool,
) -> list[str]:
    # Snapshot the render inputs so a cache key and its result describe the
    # same entry even when the background agent updates the live object.
    entry = TranscriptEntry(0, kind, body, tool_name, status, collapsed, summary, phase, tool_summary)
    rendered: list[str] = []
    if entry.kind == "user":
        rendered.extend(_render_user_turn(entry, cols))
        rendered.append("")
        return rendered

    if entry.kind == "assistant":
        if entry.status == "error":
            rendered.append(f"  {BRIGHT_RED}✖{RESET} {BRIGHT_RED}{BOLD}Error{RESET}")
        else:
            rendered.append(f"  {BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}")
        content, _ = parse_assistant_text(entry.body)
        width = max(2, cols - 4)
        for line in app.render_markdownish(content, width=width).splitlines() or [""]:
            if "\t" not in line and string_display_width(line) <= width:
                rendered.append(f"  {line}")
            else:
                rendered.extend(f"  {part}" for part in wrap_text(line, width).split("\n"))
        rendered.append("")
        return rendered

    if entry.kind == "progress":
        content, _ = parse_assistant_text(entry.body)
        body_lines = content.splitlines() or [""]
        for index, line in enumerate(body_lines):
            prefix = f"{app.ACCENT}{ICON_DOT}{RESET} " if index == 0 else "  "
            for part_index, part in enumerate(wrap_text(line, max(2, cols - 5)).split("\n")):
                marker = prefix if part_index == 0 else "  "
                rendered.append(f"  {marker}{SUBTLE}{part}{RESET}")
        rendered.append("")
        return rendered

    if entry.kind == "thinking":
        running = entry.status == "running"
        label = "Thinking…" if running else "Thought"
        rendered.append(f"  {app.ACCENT}✻{RESET} {SUBTLE}{ITALIC}{label}{RESET}")
        for line in (entry.body or "").splitlines() or [""]:
            rendered.extend(
                f"    {SUBTLE}{ITALIC}{part}{RESET}" for part in wrap_text(line, max(2, cols - 6)).split("\n")
            )
        rendered.append("")
        return rendered

    if entry.kind == "tool":
        rendered.extend(render_tool_activity(entry, cols, agent_hint=agent_hint))
        rendered.append("")

    return rendered


_render_cached_stream_entry = lru_cache(maxsize=4096)(_render_stream_entry)


_render_active_stream_entry = lru_cache(maxsize=4)(_render_stream_entry)


def _stream_window_rows(total: int, scroll_offset: int, height: int) -> list[int | None]:
    """Rendered-line index on each transcript row; None marks the scroll marker."""
    max_offset = max(0, total - height)
    offset = max(0, min(scroll_offset, max_offset))
    end = total - offset
    start = max(0, end - height)
    rows: list[int | None] = list(range(start, end))
    if offset > 0:
        rows.insert(0, None)
    return rows[: max(0, height)]


def _window_stream_transcript(rendered: list[str] | _StreamLayout, scroll_offset: int, height: int) -> list[str]:
    """The ``height`` rows ending ``scroll_offset`` rows above the bottom."""
    total = len(rendered)
    max_offset = max(0, total - height)
    offset = max(0, min(scroll_offset, max_offset))
    pct = int(offset / max_offset * 100) if max_offset > 0 else 0
    marker = f"  {BORDER}──{RESET} {SUBTLE}↑ {offset}/{max_offset} ({pct}%){RESET} {BORDER}──{RESET}"
    return [marker if index is None else rendered[index] for index in _stream_window_rows(total, offset, height)]


def _anchored_scroll_offset(total: int, height: int, line_index: int, row: int) -> int:
    """Scroll offset that shows ``line_index`` on screen ``row`` (as close as possible)."""
    # A scrolled-back view spends row 0 on the marker, shifting content down one.
    offset = total - height - (line_index - max(row, 1) + 1)
    return max(0, min(offset, max(0, total - height)))


def _toggle_latest_activity_group(state: ScreenState) -> bool:
    with state.stream_lock:
        groups = _finished_activity_groups(state.transcript, state.streaming_entry_id)
    if not groups:
        return False
    group_id = list(groups)[-1]
    rows = [row for row, header in state.activity_header_rows.items() if header == group_id]
    _toggle_activity_group(state, group_id, rows[0] if rows else None)
    return True


def _render_stream_header(args: TtyAppArgs, state: ScreenState, cols: int) -> str:
    """Render a calm single-line top context bar for the conversation stream."""
    width = max(8, cols - 1)
    folder = Path(args.cwd).name or str(args.cwd)
    runtime = args.runtime or {}
    model = model_display_name(runtime) if runtime else "unknown"
    effort = runtime.get("reasoningEffort", "default")
    left = f"  {BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET} {TEXT_FAINT}·{RESET} {CYAN}{folder}{RESET}"
    right = f"{SUBTLE}{model} · {effort}{RESET} "
    right_budget = max(0, width - string_display_width(left) - 2)
    if string_display_width(right) > right_budget:
        right = truncate_plain(right, right_budget) if right_budget >= 8 else ""
    gap = max(1, width - string_display_width(left) - string_display_width(right))
    row = f"{left}{' ' * gap}{right}"
    return paint_row(truncate_plain(row, width), width, SURFACE_BG)


def _compute_scrollbar(total: int, height: int, scroll_offset: int) -> tuple[int, int]:
    """Return ``(thumb_top, thumb_height)`` for a vertical scrollbar track."""
    max_offset = max(1, total - height)
    thumb_height = max(1, min(height - 1, round(height * height / total))) if height > 1 else 1
    track_span = max(0, height - thumb_height)
    clamped = max(0, min(scroll_offset, max_offset))
    top_ratio = (max_offset - clamped) / max_offset
    thumb_top = round(top_ratio * track_span)
    return thumb_top, thumb_height


def _render_stream_screen(args: TtyAppArgs, state: ScreenState) -> None:
    """Render the active conversation stream with rounded composer and optional sidebar."""
    state.trace_refresh_deferred = False
    cols, rows = app._get_terminal_size()
    cols = max(8, cols)
    rows = max(8, rows)
    state.home_foreground = None
    # Repopulated below only when the transcript is actually on screen.
    state.activity_header_rows = {}
    state.agent_panel_start_col = None
    state.agent_panel_actions = {}
    state.subagent_row_traces = {}
    session_id = state.session.session_id if state.session else None
    if state.agent_panel_session != session_id:
        state.agent_panel_session = session_id
        state.agent_panel_offset = 0
        state.agent_panel_live_ids.clear()
        state.agent_panel_selected_id = None
        state.agent_panel_detail_scroll = 0
        state.agent_panel_detail_key = None
        state.agent_panel_detail_view = None
    state.home_sharks_visible = False
    state.scrollbar_rect = None
    state.transcript_window_rows = []
    state.frame_renderer.row_highlights = None
    if state.provider_wizard is not None:
        state.frame_renderer.draw(render_provider_wizard(state.provider_wizard, cols, rows), cols, rows)
        return
    if state.command_picker is not None:
        state.frame_renderer.draw(render_command_picker(state.command_picker, cols, rows), cols, rows)
        return
    if state.settings_picker is not None:
        state.frame_renderer.draw(render_settings_picker(state.settings_picker, cols, rows), cols, rows)
        return
    if state.resume_picker_sessions is not None:
        frame = _render_resume_picker_lines(
            state.resume_picker_sessions,
            state.resume_picker_index,
            cols,
            rows - 1,
        )
        footer = f"  {_permission_mode_label(args)}  {SUBTLE}{Path(args.cwd).name or args.cwd}{RESET}  {SUBTLE}{len(state.resume_picker_sessions)} saved sessions{RESET}"
        state.frame_renderer.draw(frame + [footer], cols, rows)
        return

    if not state.transcript:
        app._render_home_screen(args, state, cols, rows)
        return

    model_name = (
        f"{model_display_name(args.runtime)} · {args.runtime.get('reasoningEffort', 'default')}"
        if args.runtime
        else "unknown"
    )
    block_width = max(4, cols - 4)
    margin = "  "

    pending = state.pending_approval
    menu_lines: list[str] = []
    if pending is not None:
        # Swap only the composer for the approval prompt; switching to a
        # different full-screen layout for every tool approval flashed.
        input_lines = render_permission_prompt(
            pending.request,
            expanded=pending.details_expanded,
            scroll_offset=pending.details_scroll_offset,
            selected_choice_index=pending.selected_choice_index,
            feedback_mode=pending.feedback_mode,
            feedback_input=pending.feedback_input,
        ).splitlines()
    else:
        visible_commands = _get_visible_commands(state.input, args.cwd)
        composer = _render_composer_block(args, state, cols, rows, block_width, busy_hints=True)
        if visible_commands and state.input:
            menu = render_slash_menu(
                visible_commands,
                min(state.selected_slash_index, len(visible_commands) - 1),
                max_rows=max(1, min(10, rows - len(composer) - 6)),
                width=block_width,
            )
            menu_lines = [margin + line for line in menu.splitlines()]
        input_lines = menu_lines + [margin + line for line in composer]

    agent_view = _screen_trace_view(state)
    has_top_header = rows >= 14
    status_lines = _composer_status_lines(args, state, model_name, cols, show_context_meta=not has_top_header)

    top_header = [_render_stream_header(args, state, cols)] if has_top_header else []
    header_height = len(top_header)
    reserved = header_height + len(input_lines) + len(status_lines)
    transcript_height = rows - reserved
    if transcript_height < 1:
        # A prompt taller than the screen keeps its bottom (the choices) visible.
        state.frame_renderer.draw(_truncate_frame_lines((input_lines + status_lines)[-rows:], cols, rows), cols, rows)
        return

    live_ids = {row["trace_id"] for row in agent_view["records"] if is_agent_active(row)} if agent_view else set()
    if live_ids - state.agent_panel_live_ids:
        state.agent_panel_offset = 0
    state.agent_panel_live_ids = live_ids
    todos = list(state.session.task_control.get("todos", [])) if state.session else []
    has_panel_data = bool(agent_view) or bool(todos)
    want_panel = state.sidebar_mode == "open" or (state.sidebar_mode == "auto" and has_panel_data)
    available_sidebar_width = panel_width(cols, transcript_height)
    sidebar_width = available_sidebar_width if want_panel else 0
    strip = []
    if state.sidebar_mode != "closed" and has_panel_data and not sidebar_width and transcript_height >= 5:
        strip = render_agent_strip(agent_view, cols, todos=todos)
        transcript_height -= len(strip)
    base_content_cols = cols - sidebar_width - 4 if sidebar_width else cols

    scrollbar_width = (base_content_cols - 1) if sidebar_width else (cols - 2)
    can_scroll = base_content_cols >= 12 and transcript_height >= 2
    with state.stream_lock:
        _flush_stream_fragments(state)
        text_cols = base_content_cols
        rendered = None
        if not can_scroll or not _streaming_fence_overflows(state, transcript_height):
            rendered = app._layout_stream_transcript(
                state,
                text_cols,
                row_limit=transcript_height if can_scroll else None,
                allow_agent_links=bool(available_sidebar_width),
            )
        if rendered is None:
            text_cols = scrollbar_width
            rendered = app._layout_stream_transcript(state, text_cols, allow_agent_links=bool(available_sidebar_width))
            assert rendered is not None
    header_lines = rendered.headers
    scrollbar_col = scrollbar_width if text_cols == scrollbar_width else None
    total = len(rendered)
    if state.transcript_layout_cols and text_cols != state.transcript_layout_cols:
        if state.transcript_selection is not None:
            state.transcript_selection = None
            state.selection_dragging = False
            state.selection_drag_pos = None
    anchor, state.activity_anchor = state.activity_anchor, None
    anchor_line = next((line for line, group in header_lines.items() if group == anchor[0]), None) if anchor else None
    if anchor and anchor_line is not None:
        # A toggled header stays under the pointer; its details open below it.
        transcript_row = max(0, anchor[1] - header_height)
        state.transcript_scroll_offset = _anchored_scroll_offset(total, transcript_height, anchor_line, transcript_row)
    elif state.transcript_scroll_offset > 0 and text_cols == state.transcript_layout_cols:
        # Offsets count from the bottom, so keep a scrolled-back view on the
        # same text while new output is appended below it.
        state.transcript_scroll_offset += total - state.transcript_total_lines
    state.transcript_scroll_offset = max(0, min(state.transcript_scroll_offset, total - transcript_height))
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    state.transcript_total_lines = total
    state.transcript_view_height = transcript_height
    state.transcript_layout_cols = text_cols
    state.transcript_top_row = header_height
    state.transcript_content_cols = (
        scrollbar_col if scrollbar_col is not None else (base_content_cols if sidebar_width else max(1, cols - 1))
    )
    state.transcript_rendered_lines = rendered
    window_rows = _stream_window_rows(total, state.transcript_scroll_offset, transcript_height)
    state.transcript_window_rows = window_rows
    state.activity_header_rows = {
        row + header_height: header_lines[index] for row, index in enumerate(window_rows) if index in header_lines
    }
    state.subagent_row_traces = {
        row + header_height: rendered.subagent_rows[index]
        for row, index in enumerate(window_rows)
        if index in rendered.subagent_rows
    }
    transcript_lines = _window_stream_transcript(rendered, state.transcript_scroll_offset, transcript_height)
    # Anchor the composer while new output streams in.
    transcript_lines += [""] * max(0, transcript_height - len(transcript_lines))

    transcript_lines = _truncate_frame_lines(transcript_lines, text_cols, transcript_height)
    if scrollbar_col is not None and total > transcript_height:
        thumb_top, thumb_height = _compute_scrollbar(total, transcript_height, state.transcript_scroll_offset)
        state.scrollbar_rect = (scrollbar_col, header_height, transcript_height, thumb_top, thumb_height)
        transcript_lines = [
            pad_plain(line, scrollbar_col)
            + (f"{SUBTLE}┃{RESET}" if thumb_top <= row_idx < thumb_top + thumb_height else f"{TEXT_FAINT}│{RESET}")
            for row_idx, line in enumerate(transcript_lines)
        ]
    if sidebar_width:
        detail_view = state.agent_panel_detail_view
        # Time advances even while the trace revision stays unchanged.
        now = app.time.time()
        for view in (agent_view, detail_view):
            for row in view["records"] if view else ():
                if is_agent_active(row) and row["started_at"]:
                    row["elapsed_seconds"] = max(0.0, now - row["started_at"])
        sidebar, raw_actions = render_agent_panel(
            agent_view,
            sidebar_width,
            transcript_height,
            state.agent_panel_offset,
            todos=todos,
            selected_trace_id=state.agent_panel_selected_id,
            detail_view=detail_view,
            detail_scroll=state.agent_panel_detail_scroll,
        )
        state.agent_panel_start_col = base_content_cols + 3
        state.agent_panel_actions = {row + header_height: action for row, action in raw_actions.items()}
        transcript_lines = [
            pad_plain(left, base_content_cols) + f" {BORDER}│{RESET} " + right
            for left, right in zip(transcript_lines, sidebar, strict=True)
        ]
    _project_transcript_highlights(state, window_rows, total, header_height)
    chrome = [truncate_plain(line, cols) for line in top_header + strip + input_lines + status_lines]
    frame = chrome[:header_height] + transcript_lines + chrome[header_height:]
    state.frame_renderer.draw(frame, cols, rows)
