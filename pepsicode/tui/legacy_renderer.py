"""Render the legacy terminal panels and dispatch to the active renderer."""

from __future__ import annotations

import os
import random
from typing import Any

from pepsicode.core.background_tasks import list_background_tasks
from pepsicode.tui.chrome import (
    RESET,
    SUBTLE,
    _cached_terminal_size,
    render_banner,
    render_footer_bar,
    render_panel,
    render_permission_prompt,
    render_slash_menu,
    render_status_line,
    render_tool_panel,
)
from pepsicode.tui.input import render_input_prompt
from pepsicode.tui.transcript import render_transcript

from .commands import _get_visible_commands
from .state import ScreenState, TtyAppArgs, _flush_stream_fragments, _get_session_stats

_LEGACY_CHROME_OVERHEAD = 27
_IDLE_TIPS = (
    "💡 Tip: Use /skills to see available workflows",
    "💡 Tip: Try 'analyze this project' to get started",
    "💡 Tip: Use Tab to autocomplete commands",
    "💡 Tip: Type /help for all commands",
    "💡 Tip: Use Ctrl+R to search history",
)
_banner_cache: tuple[tuple, str] = ((), "")
_footer_cache: tuple[tuple, str] = ((), "")


def _get_contextual_help(state: ScreenState, args: TtyAppArgs) -> str | None:
    if not state.is_busy and not state.pending_approval:
        return random.choice(_IDLE_TIPS)
    if state.is_busy and state.active_tool:
        return f"⏳ Running {state.active_tool}... Press Ctrl+C to cancel"
    if state.pending_approval:
        return "🔒 Permission required. Use arrow keys and Enter to choose"
    return None


def _get_transcript_body_lines(args: TtyAppArgs, state: ScreenState) -> int:
    from . import app

    return max(1, max(12, app._get_terminal_size()[1]) - _LEGACY_CHROME_OVERHEAD)


def _render_header_panel(args: TtyAppArgs, state: ScreenState) -> str:
    global _banner_cache
    stats = _get_session_stats(args, state)
    key = (
        args.cwd,
        id(args.runtime),
        stats.get("transcriptCount"),
        stats.get("messageCount"),
        stats.get("skillCount"),
        stats.get("mcpCount"),
        _cached_terminal_size(),
    )
    if _banner_cache[0] != key:
        _banner_cache = (key, render_banner(args.runtime, args.cwd, args.permissions.get_summary(), stats))
    return _banner_cache[1]


def _render_footer_cached(
    status: str | None,
    tools_enabled: bool,
    skills_enabled: bool,
    background_tasks: list[dict[str, Any]],
    mode: str = "auto",
    plan: bool = False,
) -> str:
    global _footer_cache
    key = (status, tools_enabled, skills_enabled, len(background_tasks), mode, plan, _cached_terminal_size())
    if _footer_cache[0] != key:
        _footer_cache = (key, render_footer_bar(status, tools_enabled, skills_enabled, background_tasks, mode, plan))
    return _footer_cache[1]


def _render_prompt_panel(state: ScreenState, cwd: str | None = None) -> str:
    from . import app

    commands = _get_visible_commands(state.input, cwd)
    cols, _ = app._get_terminal_size()
    body = render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 4))
    if pending_image_count := len(getattr(state, "pending_images", [])):
        body += f"\n  [图片 ×{pending_image_count}] · Ctrl+G 删除最近一张"
    if commands:
        body += "\n" + render_slash_menu(commands, min(state.selected_slash_index, len(commands) - 1))
    return render_panel("prompt", body)


def _render_screen(args: TtyAppArgs, state: ScreenState) -> None:
    from . import app

    if (
        os.environ.get("pepsicode_LEGACY_TUI") != "1"
        or state.settings_picker
        or state.provider_wizard
        or state.command_picker
    ):
        app._render_stream_screen(args, state)
        return
    _flush_stream_fragments(state)
    bg_tasks = list_background_tasks()
    cols, rows = app._get_terminal_size()
    footer = _render_footer_cached(
        state.status,
        True,
        bool(args.tools.get_skills()),
        bg_tasks,
        args.permissions.access_mode.value,
        args.permissions.is_plan_mode,
    )
    sections = [_render_header_panel(args, state)]
    if pa := state.pending_approval:
        sections.extend(
            [
                render_permission_prompt(
                    pa.request,
                    expanded=pa.details_expanded,
                    scroll_offset=pa.details_scroll_offset,
                    selected_choice_index=pa.selected_choice_index,
                    feedback_mode=pa.feedback_mode,
                    feedback_input=pa.feedback_input,
                ),
                render_panel("activity", render_tool_panel(state.active_tool, state.recent_tools, bg_tasks)),
                footer,
            ]
        )
        state.frame_renderer.draw("\n\n".join(sections).splitlines(), cols, rows)
        return
    body_lines = _get_transcript_body_lines(args, state)
    with state.stream_lock:
        count = len(state.transcript)
        body = (
            render_transcript(state.transcript, state.transcript_scroll_offset, body_lines)
            if count
            else f"{render_status_line(None)}\n\nType /help for commands."
        )
    sections.extend(
        [
            render_panel("session feed", body, right_title=f"{count} events", min_body_lines=body_lines),
            _render_prompt_panel(state, args.cwd),
            footer,
        ]
    )
    frame_text = "\n\n".join(sections)
    if help_text := _get_contextual_help(state, args):
        frame_text += f"\n{SUBTLE}{help_text}{RESET}"
    state.frame_renderer.draw(frame_text.splitlines(), cols, rows)
