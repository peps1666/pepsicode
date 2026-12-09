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


def _get_contextual_help(state: ScreenState, args: TtyAppArgs) -> str | None:
    """Return a contextual help hint relevant to the current screen state."""
    # Idle state - show a random quick tip
    if not state.is_busy and not state.pending_approval:
        tips = [
            "💡 Tip: Use /skills to see available workflows",
            "💡 Tip: Try 'analyze this project' to get started",
            "💡 Tip: Use Tab to autocomplete commands",
            "💡 Tip: Type /help for all commands",
            "💡 Tip: Use Ctrl+R to search history",
        ]
        return random.choice(tips)

    # Tool running - show a cancel hint
    if state.is_busy and state.active_tool:
        return f"⏳ Running {state.active_tool}... Press Ctrl+C to cancel"

    # Permission approval pending
    if state.pending_approval:
        return "🔒 Permission required. Use arrow keys and Enter to choose"

    return None


_HEADER_LINES_ESTIMATE = 10  # banner panel: top/title/divider + 5 body lines + bottom


_PROMPT_LINES_ESTIMATE = 7  # prompt panel: top border + title + divider + 3 body + bottom border


_FOOTER_LINES = 2  # status line plus optional contextual help


_GAPS = 4


_TRANSCRIPT_FRAME_LINES = 4  # top/bottom border + title + empty


def _get_transcript_body_lines(args: TtyAppArgs, state: ScreenState) -> int:
    from . import app

    _, rows = app._get_terminal_size()
    rows = max(12, rows)
    # Use cached estimates instead of re-rendering header/prompt just to count lines
    chrome_overhead = _HEADER_LINES_ESTIMATE + _PROMPT_LINES_ESTIMATE + _FOOTER_LINES + _GAPS + _TRANSCRIPT_FRAME_LINES
    return max(1, rows - chrome_overhead)


_banner_cache: dict[str, tuple[tuple, str]] = {"key": ((), "")}


def _render_header_panel(args: TtyAppArgs, state: ScreenState) -> str:
    """Render the top banner panel with model info, cwd, and session stats.

    The result is cached to avoid re-rendering when stats haven't changed.
    """
    stats = _get_session_stats(args, state)
    cache_key = (
        args.cwd,
        id(args.runtime),
        stats.get("transcriptCount"),
        stats.get("messageCount"),
        stats.get("skillCount"),
        stats.get("mcpCount"),
        _cached_terminal_size(),
    )
    cached = _banner_cache.get("key")
    if cached and cached[0] == cache_key:
        return cached[1]
    result = render_banner(
        args.runtime,
        args.cwd,
        args.permissions.get_summary(),
        stats,
    )
    _banner_cache["key"] = (cache_key, result)
    return result


_footer_cache: dict[str, tuple[tuple, str]] = {"key": ((), "")}


def _render_footer_cached(
    status: str | None,
    tools_enabled: bool,
    skills_enabled: bool,
    background_tasks: list[dict[str, Any]],
    mode: str = "auto",
    plan: bool = False,
) -> str:
    """Render the bottom status bar with caching to reduce flicker.

    Shows current operation status, tool/skill availability, and background tasks.
    """
    cache_key = (
        status,
        tools_enabled,
        skills_enabled,
        len(background_tasks),
        mode,
        plan,
        _cached_terminal_size(),
    )
    cached = _footer_cache.get("key")
    if cached and cached[0] == cache_key:
        return cached[1]
    result = render_footer_bar(status, tools_enabled, skills_enabled, background_tasks, mode, plan)
    _footer_cache["key"] = (cache_key, result)
    return result


def _render_prompt_panel(state: ScreenState, cwd: str | None = None) -> str:
    from . import app

    commands = _get_visible_commands(state.input, cwd)
    cols, _ = app._get_terminal_size()
    prompt_body = render_input_prompt(state.input, state.cursor_offset, width=max(5, cols - 4))
    pending_image_count = len(getattr(state, "pending_images", []))
    if pending_image_count:
        prompt_body += f"\n  [图片 ×{pending_image_count}] · Ctrl+G 删除最近一张"
    if commands:
        prompt_body += "\n" + render_slash_menu(
            commands,
            min(state.selected_slash_index, len(commands) - 1),
        )
    return render_panel("prompt", prompt_body)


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

    _render_legacy_screen(args, state)


def _render_legacy_screen(args: TtyAppArgs, state: ScreenState) -> None:
    from . import app

    _flush_stream_fragments(state)
    background_tasks = list_background_tasks()

    # Get contextual help text
    contextual_help = _get_contextual_help(state, args)

    # Build the entire frame into a buffer, then write once
    buf: list[str] = []
    cols, rows = app._get_terminal_size()

    # Header
    buf.append(_render_header_panel(args, state))
    buf.append("\n\n")

    has_skills = len(args.tools.get_skills()) > 0

    if state.pending_approval:
        # Permission approval overlay
        buf.append(
            render_permission_prompt(
                state.pending_approval.request,
                expanded=state.pending_approval.details_expanded,
                scroll_offset=state.pending_approval.details_scroll_offset,
                selected_choice_index=state.pending_approval.selected_choice_index,
                feedback_mode=state.pending_approval.feedback_mode,
                feedback_input=state.pending_approval.feedback_input,
            )
        )
        buf.append("\n\n")
        buf.append(
            render_panel(
                "activity",
                render_tool_panel(state.active_tool, state.recent_tools, background_tasks),
            )
        )
        buf.append("\n\n")
        buf.append(
            _render_footer_cached(
                state.status,
                True,
                has_skills,
                background_tasks,
                args.permissions.access_mode.value,
                args.permissions.is_plan_mode,
            )
        )
        state.frame_renderer.draw("".join(buf).splitlines(), cols, rows)
        return

    body_lines = _get_transcript_body_lines(args, state)
    with state.stream_lock:
        transcript_count = len(state.transcript)
        transcript_body = (
            render_transcript(state.transcript, state.transcript_scroll_offset, body_lines)
            if transcript_count
            else f"{render_status_line(None)}\n\nType /help for commands."
        )
    buf.append(
        render_panel(
            "session feed",
            transcript_body,
            right_title=f"{transcript_count} events",
            min_body_lines=body_lines,
        )
    )
    buf.append("\n\n")

    # Prompt
    buf.append(_render_prompt_panel(state, args.cwd))
    buf.append("\n\n")

    # Footer (cached)
    buf.append(
        _render_footer_cached(
            state.status,
            True,
            has_skills,
            background_tasks,
            args.permissions.access_mode.value,
            args.permissions.is_plan_mode,
        )
    )

    # Contextual help line
    if contextual_help:
        buf.append(f"\n{SUBTLE}{contextual_help}{RESET}")

    state.frame_renderer.draw("".join(buf).splitlines(), cols, rows)
