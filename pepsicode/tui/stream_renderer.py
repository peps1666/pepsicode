from __future__ import annotations

import os
import time
from collections.abc import Iterator
from copy import deepcopy
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import Any

from pepsicode.agents.status import SUBAGENT_TOOLS, extract_trace_id, is_agent_active
from pepsicode.core.session import SessionMetadata
from pepsicode.core.thinking_stats import (
    estimate_tokens,
    format_thinking_metrics,
    format_token_count,
    split_thinking_stages,
)
from pepsicode.llm.assistant_text import parse_assistant_text
from pepsicode.llm.model_settings import model_display_name
from pepsicode.tui import chrome as _c
from pepsicode.tui.agent_panel import panel_width, render_agent_panel, render_agent_strip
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

_BUSY_SPINNER_INTERVAL = 0.1
_HOME_WORDMARK = (
    ("█▀▀█ █▀▀ █▀▀█ █▀▀ ▀█▀", "█▀▀ █▀▀█ █▀▀▄ █▀▀"),
    ("█▄▄█ █▀▀ █▄▄█ ▀▀█  █ ", "█   █  █ █  █ █▀▀"),
    ("▀    ▀▀▀ ▀    ▀▀▀ ▀▀▀", "▀▀▀ ▀▀▀▀ ▀▀▀  ▀▀▀"),
)
_MODALS = (
    ("provider_wizard", render_provider_wizard),
    ("command_picker", render_command_picker),
    ("settings_picker", render_settings_picker),
)
_MODAL_ATTRS = (
    "pending_approval",
    "provider_wizard",
    "command_picker",
    "settings_picker",
    "resume_picker_sessions",
    "exit_requested_at",
)


def _runtime_model(runtime: dict | None) -> tuple[str, str]:
    return (
        (model_display_name(runtime), runtime.get("reasoningEffort", "default")) if runtime else ("unknown", "default")
    )


def _get_stream_max_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    if state.transcript_view_height > 0:
        return max(0, state.transcript_total_lines - state.transcript_view_height)
    rows = max(10, app._get_terminal_size()[1])
    visible = _get_visible_commands(state.input, args.cwd)
    return max(
        0, state.transcript_total_lines - max(1, rows - (5 + (len(visible) + 3 if visible and state.input else 0)))
    )


def _truncate_frame_lines(lines: list[str], cols: int, rows: int) -> list[str]:
    w = max(1, cols)
    return [_c.truncate_plain(line, w) for line in lines[: max(1, rows)]]


def _style_path(raw_path: str, max_width: int, leaf_color: str = _c.TEXT) -> str:
    shown = _c.truncate_path_middle(raw_path, max(1, max_width))
    sep = max(shown.rfind("/"), shown.rfind("\\"))
    if 0 <= sep < len(shown) - 1:
        return f"{_c.SUBTLE}{shown[: sep + 1]}{_c.RESET}{leaf_color}{shown[sep + 1 :]}{_c.RESET}"
    return f"{leaf_color}{shown}{_c.RESET}"


def _render_home_brand(
    cols: int, rows: int, model: str = "", effort: str = "", folder: str = "", cwd: str = ""
) -> list[str]:
    if rows >= 16 and cols >= 54:
        dir_text = (
            _style_path(cwd, max(12, cols - 10), leaf_color=_c.CYAN)
            if cwd
            else (f"{_c.CYAN}{folder}{_c.RESET}" if folder else "")
        )
        hero = [
            f"{_c.BRIGHT_WHITE}{_c.BOLD}{left}{_c.RESET}  {_c.BRAND_LIME}{_c.BOLD}{right}{_c.RESET}"
            for left, right in _HOME_WORDMARK
        ]
        model_line = (
            f"{_c.TEXT_FAINT}模型{_c.RESET}  {_c.TEXT}{model}{_c.RESET}"
            + (f"  {_c.SUBTLE}· {effort}{_c.RESET}" if effort else "")
            if model
            else f"{_c.TEXT_FAINT}终端编程搭档{_c.RESET}"
        )
        hero.extend([f"{_c.SUBTLE}{DISPLAY_VERSION} · 本地终端编程代理{_c.RESET}", "", model_line])
        if dir_text:
            hero.append(f"{_c.TEXT_FAINT}目录{_c.RESET}  {dir_text}")
        return hero
    lines = [f"{_c.BRIGHT_WHITE}{_c.BOLD}pepsi{_c.BRAND_LIME}code{_c.RESET}  {_c.SUBTLE}{DISPLAY_VERSION}{_c.RESET}"]
    if rows >= 10:
        lines.append(f"{_c.SUBTLE}本地终端编程代理{_c.RESET}")
    return lines


def _permission_mode_label(args: TtyAppArgs) -> str:
    perms = getattr(args, "permissions", None)
    mode = getattr(getattr(perms, "access_mode", None), "value", "auto")
    risky, plan = mode in {"full_access", "trust_commands"}, getattr(perms, "is_plan_mode", False)
    return (
        f"{app.BRIGHT_CYAN if plan else app.ACCENT}{_c.BOLD}{'PLAN ' if plan else 'BUILD'}{_c.RESET} "
        f"{_c.YELLOW if risky else _c.SUBTLE}{mode}{' 高风险' if risky else ''}{_c.RESET}"
    )


def _composer_border_color(args: TtyAppArgs, state: ScreenState) -> str:
    perms = getattr(args, "permissions", None)
    if getattr(state, "is_busy", False):
        return _c.BRAND_LIME_DIM
    if getattr(perms, "is_plan_mode", False):
        return _c.PLAN_ACCENT
    return (
        _c.YELLOW
        if getattr(getattr(perms, "access_mode", None), "value", "auto") in {"full_access", "trust_commands"}
        else _c.BORDER
    )


def _busy_phase_label(state: ScreenState) -> str:
    if getattr(state, "cancellation_event", None) is not None and state.cancellation_event.is_set():
        return "正在停止并立即发送…" if getattr(state, "pending_interrupt_send", None) else "正在停止…"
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
    if not state.is_busy or state.pending_approval is not None:
        return False
    if state._spinner_last_tick_at > 0.0 and now - state._spinner_last_tick_at < _BUSY_SPINNER_INTERVAL:
        return False
    state._spinner_last_tick_at, state._animation_frame = now, state._animation_frame + 1
    return True


def _image_hint(count: int, pad: str = "  ") -> str:
    return f"{pad}{_c.CYAN}[图片 ×{count}]{_c.RESET} {_c.SUBTLE}· Ctrl+G 删除最近一张{_c.RESET}"


def _busy_queue_hint(state: ScreenState, pad: str = "") -> str:
    queued = len(getattr(state, "pending_inputs", []))
    return f"{pad}{_c.SUBTLE}Enter 加入候选 · Alt+Enter 完成后执行 · Ctrl+X 停止并立即发送 · {queued} 候选 · Ctrl+C 停止{_c.RESET}"


_IDLE_IMAGE_NOTICE_PREFIXES = (
    "No image in the clipboard",
    "Clipboard ",
    "Image exceeds ",
    "Image clipboard paste ",
    "Unsupported image format",
    "Cannot read image:",
    "Image file not found:",
)


def _idle_status_notice(state: ScreenState) -> str | None:
    status = getattr(state, "status", None)
    return status if isinstance(status, str) and status.startswith(_IDLE_IMAGE_NOTICE_PREFIXES) else None


def _busy_status_notice(state: ScreenState) -> str | None:
    status = getattr(state, "status", None)
    if (
        not status
        or status in {"Thinking...", "Instruction queued for the next response", "Follow-up queued"}
        or status.startswith("Running ")
    ):
        return None
    return status


def _render_pending_queue_block(
    state: ScreenState, block_width: int, *, left_margin: int = 2
) -> tuple[list[str], list[tuple[int, int, int, tuple[str, Any]]]]:
    lines: list[str] = []
    actions: list[tuple[int, int, int, tuple[str, Any]]] = []
    if pending_send := getattr(state, "pending_interrupt_send", None):
        cancel_btn = f"{_c.SUBTLE}[■]{_c.RESET}"
        cancel_w = _c.string_display_width(cancel_btn)
        prefix = f"{_c.BRAND_LIME}{_c.BOLD}⚡ 停止后立即发送：{_c.RESET}"
        prefix_w = _c.string_display_width(prefix)
        preview = _c.truncate_plain(" ".join(pending_send.split()), max(4, block_width - prefix_w - cancel_w - 2))
        gap = max(1, block_width - prefix_w - _c.string_display_width(preview) - cancel_w)
        x_cancel = left_margin + prefix_w + _c.string_display_width(preview) + gap
        actions.append((len(lines), x_cancel, x_cancel + cancel_w, ("cancel_interrupt_send", None)))
        lines.append(f"{prefix}{_c.TEXT}{preview}{_c.RESET}{' ' * gap}{cancel_btn}")
    pending_items = list(getattr(state, "pending_inputs", []))
    if not pending_items:
        return lines, actions
    header = (
        f"{app.ACCENT}{_c.BOLD}待发送候选 ({len(pending_items)}){_c.RESET}  {_c.SUBTLE}↑ 立即发送 · ■ 撤回{_c.RESET}"
    )
    lines.append(_c.truncate_plain(header, block_width))
    send_btn = f"{_c.BRAND_LIME}{_c.BOLD}[↑]{_c.RESET}"
    take_btn = f"{_c.SUBTLE}[■]{_c.RESET}"
    send_w, take_w = _c.string_display_width(send_btn), _c.string_display_width(take_btn)
    btns_w = send_w + 1 + take_w
    for idx, item in enumerate(pending_items[:3]):
        item_id = item.get("id", "")
        is_steer = item.get("mode") == "steer"
        tag = f"{_c.CYAN}[补充]{_c.RESET}" if is_steer else f"{_c.YELLOW}[后续]{_c.RESET}"
        prefix = f"{_c.SUBTLE}{idx + 1}.{_c.RESET} {tag} "
        prefix_w = _c.string_display_width(prefix)
        raw_text = " ".join((item.get("display_content") or item.get("content") or "").split())
        if prefix_w + btns_w + 4 <= block_width:
            preview = _c.truncate_plain(raw_text, max(4, block_width - prefix_w - btns_w - 2))
            prev_w = _c.string_display_width(preview)
            gap = max(1, block_width - prefix_w - prev_w - btns_w)
            x_send = left_margin + prefix_w + prev_w + gap
            x_take = x_send + send_w + 1
            if item_id:
                actions.append((len(lines), x_send, x_send + send_w, ("stop_and_send_queued", item_id)))
                actions.append((len(lines), x_take, x_take + take_w, ("remove_queued", item_id)))
            lines.append(f"{prefix}{_c.TEXT}{preview}{_c.RESET}{' ' * gap}{send_btn} {take_btn}")
        else:
            lines.append(_c.truncate_plain(f"{prefix}{_c.TEXT}{raw_text}{_c.RESET}", block_width))
    if len(pending_items) > 3:
        lines.append(_c.truncate_plain(f"{_c.SUBTLE}… 还有 {len(pending_items) - 3} 条候选消息{_c.RESET}", block_width))
    return lines, actions


def _busy_top_right_controls(
    block_width: int, *, left_margin: int = 2
) -> tuple[str, list[tuple[int, int, int, tuple[str, Any]]]]:
    if block_width >= 68:
        send_seg, sep_seg, stop_seg = "Ctrl+X 立即发送", " · ", "Ctrl+C 停止"
    elif block_width >= 48:
        send_seg, sep_seg, stop_seg = "^X 立即发", " · ", "^C 停止"
    else:
        stop_seg = "^C 停止"
        stop_w = _c.string_display_width(stop_seg)
        r_start = left_margin + block_width - 2 - (stop_w + 2) + 1
        return f"{_c.SUBTLE}{stop_seg}{_c.RESET}", [(0, r_start, r_start + stop_w, ("stop_turn", None))]
    send_w, sep_w, stop_w = (
        _c.string_display_width(send_seg),
        _c.string_display_width(sep_seg),
        _c.string_display_width(stop_seg),
    )
    r_txt_w = send_w + sep_w + stop_w + 2
    r_start = left_margin + block_width - 2 - r_txt_w + 1
    x_stop = r_start + send_w + sep_w
    return (
        f"{_c.SUBTLE}{send_seg}{sep_seg}{stop_seg}{_c.RESET}",
        [
            (0, r_start, r_start + send_w, ("stop_and_send", None)),
            (0, x_stop, x_stop + stop_w, ("stop_turn", None)),
        ],
    )


def _render_composer_block(
    args: TtyAppArgs,
    state: ScreenState,
    cols: int,
    rows: int,
    block_width: int,
    *,
    busy_hints: bool = False,
    actions_out: list[tuple[int, int, int, tuple[str, Any]]] | None = None,
    left_margin: int = 2,
) -> list[str]:
    use_box = rows >= 11 and cols >= 36 and block_width >= 20
    prompt_width = max(4, block_width - 4) if use_box else block_width
    state.composer_prompt_width = prompt_width
    img_count, is_busy = len(getattr(state, "pending_images", [])), getattr(state, "is_busy", False)
    spin, phase = _c.spinner_char(getattr(state, "_animation_frame", 0)), _busy_phase_label(state) if is_busy else ""
    if use_box:
        prompt_lines, state.composer_scroll_row, cursor_row, total_rows = render_multiline_input(
            state.input,
            state.cursor_offset,
            width=prompt_width,
            max_lines=max(1, min(6, (rows - 6) // 3)),
            scroll_row=state.composer_scroll_row,
        )
        body = list(prompt_lines) + ([_image_hint(img_count, " ")] if img_count else [])
        top_title = f"{_c.BRAND_LIME}{spin}{_c.RESET} {_c.YELLOW}{_c.BOLD}{phase}{_c.RESET}" if is_busy else ""
        top_hits: list[tuple[int, int, int, tuple[str, Any]]] = []
        if is_busy:
            top_right, top_hits = _busy_top_right_controls(block_width, left_margin=left_margin)
        else:
            top_right = (
                f"{_c.SUBTLE}第 {cursor_row + 1}/{total_rows} 行{_c.RESET}" if total_rows > len(prompt_lines) else ""
            )
        lines = _c.render_box(
            body, block_width, title=top_title, right_title=top_right, border_color=_composer_border_color(args, state)
        )
        if busy_hints and is_busy:
            if actions_out is not None:
                actions_out.extend(top_hits)
            if notice := _busy_status_notice(state):
                lines.append(f"{_c.YELLOW}{_c.truncate_plain(notice, block_width)}{_c.RESET}")
        elif not is_busy and (notice := _idle_status_notice(state)):
            lines.append(f"{_c.YELLOW}{_c.truncate_plain(notice, block_width)}{_c.RESET}")
        return lines
    state.composer_scroll_row = 0
    lines = [
        f"{_c.BORDER}{'─' * block_width}{_c.RESET}",
        render_input_prompt(state.input, state.cursor_offset, width=prompt_width),
    ]
    if img_count:
        lines.append(_image_hint(img_count))
    if busy_hints and is_busy:
        lines.append(f"  {_c.BRAND_LIME}{spin}{_c.RESET} {_c.YELLOW}{phase}{_c.RESET}")
        if notice := _busy_status_notice(state):
            lines.append(f"  {_c.YELLOW}{_c.truncate_plain(notice, max(1, block_width - 2))}{_c.RESET}")
    return lines


def _screen_trace_view(state: ScreenState) -> dict | None:
    session = state.session
    state.trace_refresh_deferred = False
    if session is None:
        state.trace_cache_summary = None
        return None
    traces = session.agent_traces
    if not session._tree_lock.acquire(blocking=False):
        state.trace_refresh_deferred = True
        cached = state.trace_cache_view
        if state.trace_cache_key and state.trace_cache_key[0] == session.session_id and cached:
            return cached if cached["records"] or cached["persistence_error"] else None
        state.trace_cache_summary = None
        return None
    try:
        control = session.task_control
        if not (traces.has_records() or traces.persistence_error or control.get("orchestration")):
            state.trace_cache_key = state.trace_cache_view = state.trace_cache_summary = (
                state.agent_panel_selected_id
            ) = None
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
            state.trace_cache_view, state.trace_cache_key = view, deepcopy(key)
            recent = sorted(view["records"], key=lambda r: (not r["historical"], r["started_at"]), reverse=True)
            agent = next((r for r in recent[:4] if not r["historical"] and r["activities"]), None)
            state.trace_cache_summary = f"{agent['name']} ? {agent['activities'][-1]['summary']}" if agent else None
        if selected := state.agent_panel_selected_id:
            detail_key = (state.trace_cache_key, selected)
            if state.agent_panel_detail_key != detail_key:
                detail = app.session_trace_view(session, trace_id=selected)
                state.agent_panel_detail_view, state.agent_panel_detail_key = detail, detail_key
                if not detail["records"]:
                    state.agent_panel_selected_id, state.agent_panel_detail_scroll = None, 0
    finally:
        session._tree_lock.release()
    view = state.trace_cache_view
    return view if view and (view["records"] or view["persistence_error"]) else None


def _active_subagent_summary(state: ScreenState) -> str | None:
    return (
        state.trace_cache_summary
        if state.is_busy and state.session and state.session.agent_traces.has_records()
        else None
    )


def _composer_status_lines(
    args: TtyAppArgs, state: ScreenState, model: str, cols: int, *, show_context_meta: bool = True
) -> list[str]:
    width, mode, subagent, hint = (
        max(1, cols - 4),
        _permission_mode_label(args),
        _active_subagent_summary(state),
        "Tab 切换",
    )
    if not show_context_meta:
        if state.exit_requested_at is not None:
            return ["  " + _c.truncate_plain(f"{_c.YELLOW}Press Ctrl+C again to exit{_c.RESET}", width)]
        left_base = mode + (f" {_c.SUBTLE}· {subagent}{_c.RESET}" if subagent else "")
        left_hint = f"{left_base} {_c.SUBTLE}· {hint}{_c.RESET}" if not state.is_busy else left_base
        if state.selection_notice:
            right = f"{app.ACCENT}{_c.truncate_plain(state.selection_notice, width)}{_c.RESET}"
        else:
            right = app._render_usage_status(args, state, max(18, width - _c.string_display_width(mode) - 2))
            if not right and not state.is_busy and not state.transcript:
                ml = "Shift+Enter / Alt+Enter 换行"
                if _c.string_display_width(left_hint) + 2 + _c.string_display_width(ml) <= width:
                    right = f"{_c.TEXT_FAINT}{ml}{_c.RESET}"
        right_w = _c.string_display_width(right) if right else 0
        for cand in (left_hint, left_base):
            cand_w = _c.string_display_width(cand)
            if cand_w + (2 + right_w if right else 0) <= width:
                return [
                    "  "
                    + _c.truncate_plain(f"{cand}{' ' * (width - cand_w - right_w)}{right}" if right else cand, width)
                ]
        if right:
            fb = left_hint if _c.string_display_width(left_hint) <= width else left_base
            return ["  " + _c.truncate_plain(fb, width), "  " + _c.truncate_plain(right, width)]
        return ["  " + _c.truncate_plain(left_base, width)]
    first = mode
    if (rem := width - _c.string_display_width(mode) - 3) > 0:
        first += f" {_c.SUBTLE}· {_c.truncate_plain(model, rem)}{_c.RESET}"
    if subagent:
        first += f" {_c.SUBTLE}· {subagent}{_c.RESET}"
    if not state.is_busy and _c.string_display_width(first) + _c.string_display_width(hint) + 3 <= width:
        first += f" {_c.SUBTLE}· {hint}{_c.RESET}"
    if state.exit_requested_at is not None:
        second = f"{_c.YELLOW}Press Ctrl+C again to exit{_c.RESET}"
    elif state.selection_notice:
        second = f"{app.ACCENT}{_c.truncate_plain(state.selection_notice, width)}{_c.RESET}"
    else:
        raw_path = str(args.cwd)
        if _c.string_display_width(raw_path) > width // 2:
            raw_path = Path(args.cwd).name or raw_path
        second = _style_path(raw_path, width, leaf_color=_c.TEXT)
        path_w = _c.string_display_width(second)
        if (free := width - path_w - 2) >= 18 and (usage := app._render_usage_status(args, state, free)):
            second += " " * max(2, width - path_w - _c.string_display_width(usage)) + usage
    return ["  " + _c.truncate_plain(first, width), "  " + _c.truncate_plain(second, width)]


def _home_sharks_enabled(args: TtyAppArgs, state: ScreenState) -> bool:
    return (
        os.environ.get("PEPSI_CODE_SHARKS", "1").lower() not in {"0", "false", "off"}
        and not state.transcript
        and not state.is_busy
        and not any(m.get("role") == "user" for m in getattr(args, "messages", []))
        and not state.input.lstrip().startswith("/")
        and all(getattr(state, attr) is None for attr in _MODAL_ATTRS)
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
    model_name, effort = _runtime_model(args.runtime)
    model, folder_name = f"{model_name} · {effort}", Path(args.cwd).name or str(args.cwd)
    visible_commands, block_width = _get_visible_commands(state.input, args.cwd), max(4, cols - 4)
    content = _render_home_brand(cols, rows, model=model_name, effort=effort, folder=folder_name, cwd=str(args.cwd))
    if rows < 10:
        content = content[:1]
    if rows >= 20 and not state.input.startswith("/"):
        content += [
            "",
            f"{_c.BRIGHT_WHITE}{_c.BOLD}快速开始{_c.RESET}  {_c.SUBTLE}输入需求，或使用常用命令{_c.RESET}",
            f"{_c.BRAND_LIME}·{_c.RESET} {_c.TEXT}/provider{_c.RESET} {_c.SUBTLE}配置模型{_c.RESET}  "
            f"{_c.BRAND_LIME}·{_c.RESET} {_c.TEXT}/resume{_c.RESET} {_c.SUBTLE}继续对话{_c.RESET}  "
            f"{_c.BRAND_LIME}·{_c.RESET} {_c.TEXT}/help{_c.RESET} {_c.SUBTLE}全部命令{_c.RESET}",
        ]
    composer = _render_composer_block(args, state, cols, rows, block_width)
    status_lines = _composer_status_lines(args, state, model, cols, show_context_meta=not (rows >= 16 and cols >= 54))
    menu = (
        _c.render_slash_menu(
            visible_commands,
            min(state.selected_slash_index, len(visible_commands) - 1),
            max_rows=max(1, min(10, rows - len(composer) - len(status_lines))),
            width=block_width,
        ).splitlines()
        if visible_commands and state.input
        else []
    )
    welcome_h = max(0, rows - len(composer) - len(menu) - len(status_lines))
    frame = ["  " + line for line in content[:welcome_h]]
    frame += [""] * (welcome_h - len(frame)) + ["  " + line for line in menu + composer] + status_lines
    frame = _truncate_frame_lines(frame, cols, rows)
    state.scrollbar_rect = state.transcript_selection = state.frame_renderer.row_highlights = None
    state.transcript_window_rows, state.transcript_rendered_lines, state.home_sharks_visible = [], [], False
    state.home_foreground = (frame, cols, rows, set(range(welcome_h, rows)))
    _draw_home_foreground(state, animate=_home_sharks_enabled(args, state))


def _draw_home_foreground(state: ScreenState, *, animate: bool = True) -> None:
    if state.home_foreground is None:
        return
    frame, cols, rows, protected = state.home_foreground
    ocean_w = max(1, cols - 1)
    if animate and can_render(ocean_w, rows):
        now = app._ui_clock()
        if state.selection_dragging or getattr(state.frame_renderer, "selection", None) is not None:
            now = state.home_sharks.last_frame_at if state.home_sharks.last_frame_at is not None else now
        frame = state.home_sharks.compose(frame, ocean_w, rows, now, protected)
        state.home_sharks_visible = True
    state.frame_renderer.draw(frame, cols, rows)


def _render_usage_status(args: TtyAppArgs, state: ScreenState, width: int) -> str:
    manager, messages = getattr(args, "context_manager", None), getattr(args, "messages", [])
    has_user = any(m.get("role") == "user" for m in messages) or any(e.kind == "user" for e in state.transcript)
    has_tokens = manager is not None and (
        getattr(manager, "actual_input_tokens", 0) > 0 or getattr(manager, "actual_output_tokens", 0) > 0
    )
    if state.latest_usage is None and not state.is_busy and not has_user and not has_tokens:
        return ""
    key: tuple = (id(state.latest_usage),)
    if manager is not None:
        active_msgs = manager.messages if state.is_busy else messages
        key += (
            len(active_msgs),
            id(active_msgs),
            manager.actual_input_tokens,
            manager.actual_output_tokens,
            manager.context_window,
            manager.context_window_is_estimate,
        )
    if state.usage_stats is None or state.usage_stats_key != key:
        if manager is not None and not state.is_busy:
            manager.messages = list(messages)
        state.usage_stats, state.usage_stats_key = usage_snapshot(manager, state.latest_usage), key
    snap = state.usage_stats
    rate, ctx = snap.get("cache_hit_percentage"), snap.get("context")
    has_ctx, parts = bool(ctx and ctx.get("max_tokens")), []
    if rate is not None:
        suffix = (
            f"（{snap['cache_read']:,}/{snap['input_total']:,}）"
            if snap.get("cache_read") is not None and snap.get("input_total") is not None
            else ""
        )
        parts.append(f"缓存命中 {rate:.1f}%{suffix}")
    if has_ctx:
        est = "约" if ctx.get("is_estimate") or ctx.get("window_is_estimate") else ""
        parts.append(f"上下文 {est}{ctx['usage_percentage']:.1f}%")
    if not parts:
        return ""
    label = " · ".join(parts)
    if _c.string_display_width(label) > width:
        compact = ([f"Cache {rate:.0f}%"] if rate is not None else []) + (
            [f"Ctx {'~' if ctx['is_estimate'] or ctx['window_is_estimate'] else ''}{ctx['usage_percentage']:.0f}%"]
            if has_ctx
            else []
        )
        return f"{_c.SUBTLE}{_c.truncate_plain(' · '.join(compact), width)}{_c.RESET}"
    styled = f"{_c.SUBTLE}{label}{_c.RESET}"
    if has_ctx and _c.string_display_width(label) + 8 <= width:
        styled = f"{styled}  {_c.render_progress_bar(ctx['usage_percentage'], width=6)}"
    return _c.truncate_plain(styled, width)


def _render_resume_picker_lines(
    sessions: list[SessionMetadata], selected_index: int, cols: int, rows: int
) -> list[str]:
    width = min(max(8, cols - 2), 84)
    content_w = max(4, width - 4) if width >= 10 else width
    header = (
        []
        if rows < 12 or width < 32
        else [f"{_c.SUBTLE}选择一个本地保存的会话继续，或按 d 删除旧会话{_c.RESET}", _c.render_divider(content_w)]
    )
    visible_rows = max(1, (rows - (2 if width >= 10 else 0) - len(header)) // 2)
    selected_index = max(0, min(selected_index, len(sessions) - 1))
    start, end = _c.picker_window(selected_index, len(sessions), visible_rows)
    body = list(header)
    for idx in range(start, end):
        session = sessions[idx]
        updated = app.time.strftime("%Y-%m-%d %H:%M", app.time.localtime(session.updated_at))
        first = " ".join("".join(c if c.isprintable() else " " for c in session.first_message).split())
        title = _c.truncate_plain(first or "（待恢复的会话状态）", max(4, content_w - 2))
        if idx == selected_index:
            row_txt = f"{app.ACCENT}{_c.BOLD}>{_c.RESET} {_c.BRIGHT_WHITE}{_c.BOLD}{title}{_c.RESET}"
            body.append(_c.paint_row(_c.truncate_plain(row_txt, content_w), content_w, _c.HIGHLIGHT_BG))
        else:
            body.append(f"  {_c.TEXT}{title}{_c.RESET}")
        body.append(f"  {_c.SUBTLE}{updated} · {session.message_count} 条消息{_c.RESET}")
    return _c.frame_modal_box(
        body,
        width,
        cols,
        rows,
        title="选择要继续的对话",
        right_title=f"{selected_index + 1}/{len(sessions)}" if sessions else "0/0",
        footer=f"{_c.SUBTLE}↑/↓ 选择 · Enter 继续 · d 删除 · Esc 取消{_c.RESET}",
    )


def _render_stream_input(state: ScreenState, cols: int, visible_commands: list | None = None) -> list[str]:
    lines = [" " + render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 2))]
    if img_count := len(getattr(state, "pending_images", [])):
        lines.append(_image_hint(img_count))
    if visible_commands:
        if state.input == "/":
            lines.append(f"  {_c.SUBTLE}Type to filter, arrows to navigate, Tab to autocomplete{_c.RESET}")
        elif state.input.startswith("/"):
            n = len(visible_commands)
            lines.append(f"  {_c.SUBTLE}{n} matching command{'s' if n != 1 else ''}{_c.RESET}")
    if getattr(state, "is_busy", False):
        spin = _c.spinner_char(getattr(state, "_animation_frame", 0))
        lines.extend(
            [
                f"  {_c.BRAND_LIME}{spin}{_c.RESET} {_c.YELLOW}{_busy_phase_label(state)}{_c.RESET}",
                _busy_queue_hint(state, "  "),
            ]
        )
    return lines


def _render_stream_transcript(
    entries: list[TranscriptEntry], scroll_offset: int, height: int, cols: int
) -> tuple[list[str], int]:
    if not entries:
        return ([f"{_c.SUBTLE}Type a message to get started.{_c.RESET}"][:height], 0)
    rendered = app._build_stream_transcript_lines(entries, cols)
    return (_window_stream_transcript(rendered, scroll_offset, height), len(rendered))


def _finished_activity_groups(
    entries: list[TranscriptEntry], streaming_entry_id: int | None = None
) -> dict[int, list[TranscriptEntry]]:
    groups: dict[int, list[TranscriptEntry]] = {}
    run: list[TranscriptEntry] = []
    for entry in entries:
        if entry.kind in ("progress", "thinking", "tool"):
            run.append(entry)
            continue
        if (
            run
            and entry.kind == "assistant"
            and entry.id != streaming_entry_id
            and all(i.status != "running" for i in run)
        ):
            groups[run[0].id] = run
        run = []
    return groups


def _render_activity_header(group: list[TranscriptEntry], expanded: bool, cols: int) -> str:
    tools = sum(e.kind == "tool" for e in group)
    thoughts, failed = len(group) - tools, sum(e.status == "error" for e in group)
    base_parts = ([f"{tools} tool{'s' if tools != 1 else ''}"] if tools else []) + (
        [f"{thoughts} thought{'s' if thoughts != 1 else ''}"] if thoughts else []
    )
    thinking_entries = [e for e in group if e.kind == "thinking"]
    full_metrics = ""
    compact_metrics = ""
    if thinking_entries:
        all_timed = all(e.durationMs is not None for e in thinking_entries)
        total_ms = sum(e.durationMs or 0 for e in thinking_entries) if all_timed else 0
        exact_tokens = [e.outputTokens for e in thinking_entries if e.outputTokens is not None]
        if exact_tokens and len(exact_tokens) == len(thinking_entries):
            total_tok, estimated = sum(exact_tokens), False
        else:
            total_tok = sum(
                e.outputTokens if e.outputTokens is not None else estimate_tokens(e.body or "")
                for e in thinking_entries
            )
            estimated = True
        elapsed = (total_ms / 1000.0) if all_timed and total_ms > 0 else None
        full_metrics = format_thinking_metrics(
            tokens=total_tok,
            elapsed_seconds=elapsed,
            estimated=estimated,
            include_speed=True,
        )
        compact_metrics = format_thinking_metrics(
            tokens=total_tok,
            elapsed_seconds=elapsed,
            estimated=estimated,
            include_speed=False,
        )
    long_hint = f"click/ctrl+o to {'collapse' if expanded else 'expand'}"
    short_hint = "ctrl+o"

    def build_line(metrics_text: str, hint_text: str) -> str:
        parts = [*base_parts, *([metrics_text] if metrics_text else [])]
        summary = f" {_c.TEXT_FAINT}·{_c.RESET} ".join(f"{_c.SUBTLE}{p}{_c.RESET}" for p in parts)
        if failed:
            summary += f" {_c.TEXT_FAINT}·{_c.RESET} {_c.BRIGHT_RED}{failed} failed{_c.RESET}"
        return f"  {_c.BRAND_LIME}{'▾' if expanded else '▸'}{_c.RESET} {_c.BRIGHT_WHITE}{_c.BOLD}Activity{_c.RESET}  {summary}  {_c.TEXT_FAINT}{hint_text}{_c.RESET}"

    candidates: list[tuple[str, str]] = [
        (full_metrics, long_hint),
        (compact_metrics, long_hint),
        (compact_metrics, short_hint),
        ("", short_hint),
    ]
    seen: set[tuple[str, str]] = set()
    last = ""
    for m_txt, h_txt in candidates:
        if (m_txt, h_txt) in seen:
            continue
        seen.add((m_txt, h_txt))
        line = build_line(m_txt, h_txt)
        last = line
        if _c.string_display_width(line) <= cols:
            return line
    return _c.truncate_plain(last, cols)


def _build_stream_transcript_lines(
    entries: list[TranscriptEntry],
    cols: int,
    *,
    expanded_groups: set[int] | frozenset[int] = frozenset(),
    streaming_entry_id: int | None = None,
    header_lines: dict[int, int] | None = None,
    expanded_thinking_stages: set[tuple[int, int]] | frozenset[tuple[int, int]] = frozenset(),
    thinking_stage_rows: dict[int, tuple[int, int]] | None = None,
) -> list[str]:
    rendered: list[str] = []
    for group_id, entry, block, stage_offsets in _stream_transcript_blocks(
        entries,
        cols,
        expanded_groups,
        streaming_entry_id,
        expanded_thinking_stages=expanded_thinking_stages,
    ):
        if group_id is not None and header_lines is not None:
            header_lines[len(rendered)] = group_id
        if entry is not None and stage_offsets and thinking_stage_rows is not None:
            for rel_idx, stage_idx in stage_offsets:
                thinking_stage_rows[len(rendered) + rel_idx] = (entry.id, stage_idx)
        rendered.extend(block)
    return rendered


def _layout_stream_transcript(
    state: ScreenState, cols: int, *, row_limit: int | None = None, allow_agent_links: bool = False
) -> _StreamLayout | None:
    layout, view = _StreamLayout(), state.trace_cache_view
    session_id = state.session.session_id if state.session else None
    by_call: dict[str, str] = {}
    if allow_agent_links and view and view["session_id"] == session_id:
        for row in view["records"]:
            if row.get("parent_call_id"):
                by_call.setdefault(row["parent_call_id"], row["trace_id"])
    total = 0
    for group_id, entry, block, stage_offsets in _stream_transcript_blocks(
        state.transcript,
        cols,
        state.expanded_activity_groups,
        state.streaming_entry_id,
        agent_hint=allow_agent_links,
        expanded_thinking_stages=state.expanded_thinking_stages,
    ):
        if group_id is not None:
            layout.headers[total] = group_id
        if block:
            if entry is not None and stage_offsets:
                for rel_idx, stage_idx in stage_offsets:
                    layout.thinking_stage_rows[total + rel_idx] = (entry.id, stage_idx)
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
    if state.streaming_entry_id is None:
        return False
    entry = _stream_entry(state, state.streaming_entry_id)
    if entry is None or entry.kind != "assistant":
        return False
    content, _ = parse_assistant_text(entry.body)
    if not content.startswith("```"):
        return False
    close = content.find("\n```")
    return content.count("\n", 0, close if close >= 0 else len(content)) + 1 > height


def _stream_transcript_blocks(
    entries: list[TranscriptEntry],
    cols: int,
    expanded_groups: set[int] | frozenset[int],
    streaming_entry_id: int | None,
    *,
    agent_hint: bool = False,
    expanded_thinking_stages: set[tuple[int, int]] | frozenset[tuple[int, int]] = frozenset(),
) -> Iterator[tuple[int | None, TranscriptEntry | None, list[str], tuple[tuple[int, int], ...]]]:
    def entry_block(entry: TranscriptEntry) -> tuple[list[str], tuple[tuple[int, int], ...]]:
        if entry.kind == "thinking":
            stages_open = tuple(sorted(idx for eid, idx in expanded_thinking_stages if eid == entry.id))
            return _stream_thinking_block(entry, cols, stages_open)
        return _stream_entry_lines(entry, cols, streaming_entry_id, agent_hint=agent_hint), ()

    run: list[TranscriptEntry] = []
    for activity, items in groupby(entries, key=lambda e: e.kind in ("progress", "thinking", "tool")):
        if activity:
            run = list(items)
            continue
        for entry in items:
            if run:
                if (
                    entry.kind == "assistant"
                    and entry.id != streaming_entry_id
                    and all(i.status != "running" for i in run)
                ):
                    gid = run[0].id
                    expanded = gid in expanded_groups
                    yield gid, None, [_render_activity_header(run, expanded, cols), ""], ()
                    for item in run:
                        if expanded:
                            blk, offsets = entry_block(item)
                            yield None, item, blk, offsets
                        elif item.toolName in SUBAGENT_TOOLS:
                            blk, _ = entry_block(item)
                            yield None, item, blk[:1], ()
                else:
                    for item in run:
                        blk, offsets = entry_block(item)
                        yield None, item, blk, offsets
                run = []
            blk, offsets = entry_block(entry)
            yield None, entry, blk, offsets
    for item in run:
        blk, offsets = entry_block(item)
        yield None, item, blk, offsets


def _stream_thinking_block(
    entry: TranscriptEntry,
    cols: int,
    expanded_stages: tuple[int, ...],
) -> tuple[list[str], tuple[tuple[int, int], ...]]:
    active = entry.status == "running"
    elapsed_sec: float | None = None
    if entry.durationMs is not None:
        elapsed_sec = entry.durationMs / 1000.0
    elif active and entry.startedAt is not None:
        elapsed_sec = round(max(0.0, time.monotonic() - entry.startedAt) * 2) / 2.0
    return (_render_active_thinking_block if active else _render_cached_thinking_block)(
        cols,
        entry.body,
        entry.status,
        elapsed_sec,
        entry.outputTokens,
        expanded_stages,
    )


def _render_thinking_block(
    cols: int,
    body: str,
    status: str | None,
    elapsed_seconds: float | None,
    output_tokens: int | None,
    expanded_stages: tuple[int, ...],
) -> tuple[list[str], tuple[tuple[int, int], ...]]:
    label = "Thinking…" if status == "running" else "Thought"
    raw_text = body or ""
    tok_count = output_tokens if output_tokens is not None else estimate_tokens(raw_text)
    metrics = format_thinking_metrics(
        tokens=tok_count,
        elapsed_seconds=elapsed_seconds,
        estimated=output_tokens is None,
    )
    stages = split_thinking_stages(raw_text, max_title_chars=max(24, cols - 10))
    expandable_count = sum(1 for st in stages if st.content)
    stage_count_label = f"{len(stages)} stages" if len(stages) > 1 else ""
    head_base = f"  {app.ACCENT}✻{_c.RESET} {_c.SUBTLE}{_c.ITALIC}{label}{_c.RESET}"
    meta_parts = [p for p in (metrics, stage_count_label) if p]
    meta_str = f" {_c.TEXT_FAINT}·{_c.RESET} ".join(f"{_c.SUBTLE}{p}{_c.RESET}" for p in meta_parts)
    head_with_hint = (
        f"{head_base}  {meta_str}  {_c.TEXT_FAINT}click stage to inspect{_c.RESET}"
        if meta_str and expandable_count > 0
        else (f"{head_base}  {meta_str}" if meta_str else head_base)
    )
    head_plain = f"{head_base}  {meta_str}" if meta_str else head_base
    head = head_with_hint if _c.string_display_width(head_with_hint) <= cols else _c.truncate_plain(head_plain, cols)

    out = [head]
    stage_offsets: list[tuple[int, int]] = []
    expanded_set = set(expanded_stages)
    body_wrap_w = max(2, cols - 8)
    for st in stages:
        is_expandable = bool(st.content)
        is_expanded = is_expandable and st.index in expanded_set
        is_live_tail = status == "running" and st.index == len(stages) - 1
        if is_expandable:
            arrow_color = _c.BRAND_LIME if (is_expanded or is_live_tail) else _c.BRAND_LIME_DIM
            icon = f"{arrow_color}{'▾' if is_expanded else '▸'}{_c.RESET}"
            stage_offsets.append((len(out), st.index))
            suffix = f"  {_c.TEXT_FAINT}{format_token_count(st.tokens, estimated=True)}{_c.RESET}"
            suffix_w = _c.string_display_width(suffix)
            title_budget = max(8, cols - 6 - suffix_w)
            shown_title = _c.truncate_plain(st.title, title_budget)
            row = f"    {icon} {_c.TEXT if is_expanded else _c.SUBTLE}{shown_title}{_c.RESET}{suffix}"
        else:
            icon = f"{_c.BRAND_LIME_DIM}·{_c.RESET}"
            shown_title = _c.truncate_plain(st.title, max(8, cols - 6))
            row = f"    {icon} {_c.SUBTLE}{shown_title}{_c.RESET}"
        out.append(_c.truncate_plain(row, cols))
        if is_expanded:
            for line in st.content.splitlines() or [""]:
                for part in _c.wrap_text(line, body_wrap_w).split("\n"):
                    out.append(f"      {_c.BORDER}│{_c.RESET} {_c.SUBTLE}{_c.ITALIC}{part}{_c.RESET}")
    return out + [""], tuple(stage_offsets)


_render_cached_thinking_block = lru_cache(maxsize=4096)(_render_thinking_block)
_render_active_thinking_block = lru_cache(maxsize=4)(_render_thinking_block)


def _stream_entry_lines(
    entry: TranscriptEntry,
    cols: int,
    streaming_entry_id: int | None,
    *,
    agent_hint: bool = False,
) -> list[str]:
    if entry.kind == "thinking":
        return _stream_thinking_block(entry, cols, ())[0]
    active = entry.id == streaming_entry_id
    return (_render_active_stream_entry if active else _render_cached_stream_entry)(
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
    if kind == "user":
        w = max(8, cols - 1)
        return _render_user_card(body, w, max(2, w - 5)) + [""]
    if kind == "assistant":
        head = (
            f"  {_c.BRIGHT_RED}✖{_c.RESET} {_c.BRIGHT_RED}{_c.BOLD}Error{_c.RESET}"
            if status == "error"
            else f"  {_c.BRAND_LIME}◆{_c.RESET} {_c.BRIGHT_WHITE}{_c.BOLD}pepsi{_c.BRAND_LIME}code{_c.RESET}"
        )
        content, _ = parse_assistant_text(body)
        w, out = max(2, cols - 4), [head]
        for line in app.render_markdownish(content, width=w).splitlines() or [""]:
            if "\t" not in line and _c.string_display_width(line) <= w:
                out.append(f"  {line}")
            else:
                out.extend(f"  {part}" for part in _c.wrap_text(line, w).split("\n"))
        return out + [""]
    if kind == "progress":
        content, _ = parse_assistant_text(body)
        out = []
        for idx, line in enumerate(content.splitlines() or [""]):
            prefix = f"{app.ACCENT}{_c.ICON_DOT}{_c.RESET} " if idx == 0 else "  "
            for p_idx, part in enumerate(_c.wrap_text(line, max(2, cols - 5)).split("\n")):
                out.append(f"  {prefix if p_idx == 0 else '  '}{_c.SUBTLE}{part}{_c.RESET}")
        return out + [""]
    if kind == "thinking":
        return _render_thinking_block(cols, body, status, None, None, ())[0]
    if kind == "tool":
        entry = TranscriptEntry(0, kind, body, tool_name, status, collapsed, summary, phase, tool_summary)
        return render_tool_activity(entry, cols, agent_hint=agent_hint) + [""]
    return []


_render_cached_stream_entry = lru_cache(maxsize=4096)(_render_stream_entry)
_render_active_stream_entry = lru_cache(maxsize=4)(_render_stream_entry)


def _stream_window_rows(total: int, scroll_offset: int, height: int) -> list[int | None]:
    offset = max(0, min(scroll_offset, max(0, total - height)))
    end = total - offset
    rows: list[int | None] = list(range(max(0, end - height), end))
    if offset > 0:
        rows.insert(0, None)
    return rows[: max(0, height)]


def _window_stream_transcript(rendered: list[str] | _StreamLayout, scroll_offset: int, height: int) -> list[str]:
    total = len(rendered)
    max_offset = max(0, total - height)
    offset = max(0, min(scroll_offset, max_offset))
    pct = int(offset / max_offset * 100) if max_offset > 0 else 0
    marker = f"  {_c.BORDER}──{_c.RESET} {_c.SUBTLE}↑ {offset}/{max_offset} ({pct}%){_c.RESET} {_c.BORDER}──{_c.RESET}"
    return [marker if i is None else rendered[i] for i in _stream_window_rows(total, offset, height)]


def _anchored_scroll_offset(total: int, height: int, line_index: int, row: int) -> int:
    return max(0, min(total - height - (line_index - max(row, 1) + 1), max(0, total - height)))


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
    width, folder = max(8, cols - 1), Path(args.cwd).name or str(args.cwd)
    model, effort = _runtime_model(args.runtime)
    left = f"  {_c.BRIGHT_WHITE}{_c.BOLD}pepsi{_c.BRAND_LIME}code{_c.RESET} {_c.TEXT_FAINT}·{_c.RESET} {_c.CYAN}{folder}{_c.RESET}"
    right = f"{_c.SUBTLE}{model} · {effort}{_c.RESET} "
    budget = max(0, width - _c.string_display_width(left) - 2)
    if _c.string_display_width(right) > budget:
        right = _c.truncate_plain(right, budget) if budget >= 8 else ""
    gap = max(1, width - _c.string_display_width(left) - _c.string_display_width(right))
    return _c.paint_row(_c.truncate_plain(f"{left}{' ' * gap}{right}", width), width, _c.SURFACE_BG)


def _compute_scrollbar(total: int, height: int, scroll_offset: int) -> tuple[int, int]:
    max_offset = max(1, total - height)
    thumb_h = max(1, min(height - 1, round(height * height / total))) if height > 1 else 1
    top = round(((max_offset - max(0, min(scroll_offset, max_offset))) / max_offset) * max(0, height - thumb_h))
    return top, thumb_h


def _render_stream_screen(args: TtyAppArgs, state: ScreenState) -> None:
    state.trace_refresh_deferred = state.home_sharks_visible = False
    raw_cols, raw_rows = app._get_terminal_size()
    cols, rows = max(8, raw_cols), max(8, raw_rows)
    state.home_foreground = state.agent_panel_start_col = state.scrollbar_rect = state.frame_renderer.row_highlights = (
        None
    )
    state.activity_header_rows, state.agent_panel_actions, state.subagent_row_traces, state.transcript_window_rows = (
        {},
        {},
        {},
        [],
    )
    state.thinking_stage_rows = {}
    state.composer_actions = []
    session_id = state.session.session_id if state.session else None
    if state.agent_panel_session != session_id:
        state.agent_panel_session, state.agent_panel_offset, state.agent_panel_detail_scroll = session_id, 0, 0
        state.agent_panel_live_ids.clear()
        state.agent_panel_selected_id = state.agent_panel_detail_key = state.agent_panel_detail_view = None
    for attr, renderer in _MODALS:
        if (modal := getattr(state, attr)) is not None:
            state.frame_renderer.draw(renderer(modal, cols, rows), cols, rows)
            return
    if state.resume_picker_sessions is not None:
        frame = _render_resume_picker_lines(state.resume_picker_sessions, state.resume_picker_index, cols, rows - 1)
        footer = f"  {_permission_mode_label(args)}  {_c.SUBTLE}{Path(args.cwd).name or args.cwd}{_c.RESET}  {_c.SUBTLE}{len(state.resume_picker_sessions)} saved sessions{_c.RESET}"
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
    local_queue_actions: list[tuple[int, int, int, tuple[str, Any]]] = []
    local_composer_actions: list[tuple[int, int, int, tuple[str, Any]]] = []
    menu_count = queue_count = 0
    if (pending := state.pending_approval) is not None:
        input_lines = _c.render_permission_prompt(
            pending.request,
            expanded=pending.details_expanded,
            scroll_offset=pending.details_scroll_offset,
            selected_choice_index=pending.selected_choice_index,
            feedback_mode=pending.feedback_mode,
            feedback_input=pending.feedback_input,
        ).splitlines()
    else:
        visible = _get_visible_commands(state.input, args.cwd)
        queue_lines, local_queue_actions = _render_pending_queue_block(state, block_width, left_margin=2)
        composer = _render_composer_block(
            args, state, cols, rows, block_width, busy_hints=True, actions_out=local_composer_actions, left_margin=2
        )
        menu_lines = (
            [
                "  " + ln
                for ln in _c.render_slash_menu(
                    visible,
                    min(state.selected_slash_index, len(visible) - 1),
                    max_rows=max(1, min(10, rows - len(composer) - len(queue_lines) - 6)),
                    width=block_width,
                ).splitlines()
            ]
            if visible and state.input
            else []
        )
        menu_count, queue_count = len(menu_lines), len(queue_lines)
        input_lines = menu_lines + ["  " + line for line in queue_lines] + ["  " + line for line in composer]
    agent_view, has_top_header = _screen_trace_view(state), rows >= 14
    status_lines = _composer_status_lines(args, state, model_name, cols, show_context_meta=not has_top_header)
    top_header = [_render_stream_header(args, state, cols)] if has_top_header else []
    header_h = len(top_header)
    transcript_h = rows - header_h - len(input_lines) - len(status_lines)
    if transcript_h < 1:
        state.frame_renderer.draw(_truncate_frame_lines((input_lines + status_lines)[-rows:], cols, rows), cols, rows)
        return
    live_ids = {r["trace_id"] for r in agent_view["records"] if is_agent_active(r)} if agent_view else set()
    if live_ids - state.agent_panel_live_ids:
        state.agent_panel_offset = 0
    state.agent_panel_live_ids = live_ids
    todos = list(state.session.task_control.get("todos", [])) if state.session else []
    has_panel_data, avail_sidebar_w = bool(agent_view) or bool(todos), panel_width(cols, transcript_h)
    sidebar_w = (
        avail_sidebar_w if (state.sidebar_mode == "open" or (state.sidebar_mode == "auto" and has_panel_data)) else 0
    )
    strip: list[str] = []
    if state.sidebar_mode != "closed" and has_panel_data and not sidebar_w and transcript_h >= 5:
        strip = render_agent_strip(agent_view, cols, todos=todos)
        transcript_h -= len(strip)
    input_top_row = header_h + transcript_h + len(strip)
    queue_top_row = input_top_row + menu_count
    composer_top_row = queue_top_row + queue_count
    state.composer_actions = [
        *((queue_top_row + r, x0, x1, act) for r, x0, x1, act in local_queue_actions),
        *((composer_top_row + r, x0, x1, act) for r, x0, x1, act in local_composer_actions),
    ]
    base_cols = cols - sidebar_w - 4 if sidebar_w else cols
    sb_width, can_scroll = (base_cols - 1) if sidebar_w else (cols - 2), base_cols >= 12 and transcript_h >= 2
    with state.stream_lock:
        _flush_stream_fragments(state)
        text_cols, rendered = base_cols, None
        if not can_scroll or not _streaming_fence_overflows(state, transcript_h):
            rendered = app._layout_stream_transcript(
                state,
                text_cols,
                row_limit=transcript_h if can_scroll else None,
                allow_agent_links=bool(avail_sidebar_w),
            )
        if rendered is None:
            text_cols = sb_width
            rendered = app._layout_stream_transcript(state, text_cols, allow_agent_links=bool(avail_sidebar_w))
            assert rendered is not None
    header_lines, sb_col, total = rendered.headers, sb_width if text_cols == sb_width else None, len(rendered)
    if (
        state.transcript_layout_cols
        and text_cols != state.transcript_layout_cols
        and state.transcript_selection is not None
    ):
        state.transcript_selection, state.selection_drag_pos, state.selection_dragging = None, None, False
    anchor, state.activity_anchor = state.activity_anchor, None
    stage_anchor, state.thinking_stage_anchor = state.thinking_stage_anchor, None
    anchor_line = next((ln for ln, grp in header_lines.items() if grp == anchor[0]), None) if anchor else None
    stage_anchor_line = (
        next((ln for ln, key in rendered.thinking_stage_rows.items() if key == stage_anchor[0]), None)
        if stage_anchor
        else None
    )
    if anchor and anchor_line is not None:
        state.transcript_scroll_offset = _anchored_scroll_offset(
            total, transcript_h, anchor_line, max(0, anchor[1] - header_h)
        )
    elif stage_anchor and stage_anchor_line is not None:
        state.transcript_scroll_offset = _anchored_scroll_offset(
            total, transcript_h, stage_anchor_line, max(0, stage_anchor[1] - header_h)
        )
    elif state.transcript_scroll_offset > 0 and text_cols == state.transcript_layout_cols:
        state.transcript_scroll_offset += total - state.transcript_total_lines
    state.transcript_scroll_offset = max(0, min(state.transcript_scroll_offset, total - transcript_h))
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    state.transcript_total_lines, state.transcript_view_height = total, transcript_h
    state.transcript_layout_cols, state.transcript_top_row = text_cols, header_h
    state.transcript_content_cols = sb_col if sb_col is not None else (base_cols if sidebar_w else max(1, cols - 1))
    state.transcript_rendered_lines = rendered
    window_rows = _stream_window_rows(total, state.transcript_scroll_offset, transcript_h)
    state.transcript_window_rows = window_rows
    state.activity_header_rows = {r + header_h: header_lines[i] for r, i in enumerate(window_rows) if i in header_lines}
    state.thinking_stage_rows = {
        r + header_h: rendered.thinking_stage_rows[i]
        for r, i in enumerate(window_rows)
        if i in rendered.thinking_stage_rows
    }
    state.subagent_row_traces = {
        r + header_h: rendered.subagent_rows[i] for r, i in enumerate(window_rows) if i in rendered.subagent_rows
    }
    t_lines = _window_stream_transcript(rendered, state.transcript_scroll_offset, transcript_h)
    t_lines = _truncate_frame_lines(t_lines + [""] * max(0, transcript_h - len(t_lines)), text_cols, transcript_h)
    if sb_col is not None and total > transcript_h:
        thumb_top, thumb_h = _compute_scrollbar(total, transcript_h, state.transcript_scroll_offset)
        state.scrollbar_rect = (sb_col, header_h, transcript_h, thumb_top, thumb_h)
        t_lines = [
            _c.pad_plain(line, sb_col)
            + (f"{_c.SUBTLE}┃{_c.RESET}" if thumb_top <= r < thumb_top + thumb_h else f"{_c.TEXT_FAINT}│{_c.RESET}")
            for r, line in enumerate(t_lines)
        ]
    if sidebar_w:
        detail_view, now = state.agent_panel_detail_view, app.time.time()
        for view in (agent_view, detail_view):
            for row in view["records"] if view else ():
                if is_agent_active(row) and row["started_at"]:
                    row["elapsed_seconds"] = max(0.0, now - row["started_at"])
        sidebar, raw_actions = render_agent_panel(
            agent_view,
            sidebar_w,
            transcript_h,
            state.agent_panel_offset,
            todos=todos,
            selected_trace_id=state.agent_panel_selected_id,
            detail_view=detail_view,
            detail_scroll=state.agent_panel_detail_scroll,
        )
        state.agent_panel_start_col = base_cols + 3
        state.agent_panel_actions = {r + header_h: act for r, act in raw_actions.items()}
        t_lines = [
            _c.pad_plain(left, base_cols) + f" {_c.BORDER}│{_c.RESET} " + right
            for left, right in zip(t_lines, sidebar, strict=True)
        ]
    _project_transcript_highlights(state, window_rows, total, header_h)
    chrome = [_c.truncate_plain(line, cols) for line in top_header + strip + input_lines + status_lines]
    state.frame_renderer.draw(chrome[:header_h] + t_lines + chrome[header_h:], cols, rows)
