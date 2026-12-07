"""Full-screen TTY entry point and compatibility exports.

Modules resolve the legacy patch points on this module at call time.
Keep the re-exports here so existing imports and patches keep working.
"""

from __future__ import annotations

import logging as logging
import os as os
import random as random
import sys as sys
import threading as threading
import time as time
from collections import defaultdict as defaultdict
from collections.abc import Callable as Callable
from dataclasses import dataclass as dataclass
from dataclasses import field as field
from dataclasses import replace as replace
from pathlib import Path as Path
from typing import Any as Any
from typing import Literal as Literal
from typing import cast as cast

from pepsicode.agents.status import format_trace_view as format_trace_view
from pepsicode.agents.status import session_trace_view as session_trace_view
from pepsicode.branding import terminal_mark as terminal_mark
from pepsicode.cli.cli_commands import expand_prompt_command as expand_prompt_command
from pepsicode.cli.cli_commands import find_matching_slash_commands as find_matching_slash_commands
from pepsicode.cli.cli_commands import get_slash_commands as get_slash_commands
from pepsicode.cli.cli_commands import try_handle_local_command as try_handle_local_command
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut as parse_local_tool_shortcut
from pepsicode.cli.model_commands import update_session_model_settings as update_session_model_settings
from pepsicode.context.context_manager import ContextManager as ContextManager
from pepsicode.context.history import load_history_entries as load_history_entries
from pepsicode.context.history import save_history_entries as save_history_entries
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION as PROMPT_FORMAT_VERSION
from pepsicode.context.prompt import build_session_prompt as build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn_stream as run_agent_turn_stream
from pepsicode.core.background_tasks import list_background_tasks as list_background_tasks
from pepsicode.core.input_queue import InputMode as InputMode
from pepsicode.core.input_queue import TurnInputQueue as TurnInputQueue
from pepsicode.core.session import AutosaveManager as AutosaveManager
from pepsicode.core.session import SessionData as SessionData
from pepsicode.core.session import SessionMetadata as SessionMetadata
from pepsicode.core.session import create_new_session as create_new_session
from pepsicode.core.session import delete_session as delete_session
from pepsicode.core.session import format_session_list as format_session_list
from pepsicode.core.session import format_session_resume as format_session_resume
from pepsicode.core.session import get_latest_session as get_latest_session
from pepsicode.core.session import list_sessions as list_sessions
from pepsicode.core.session import load_session as load_session
from pepsicode.core.session import same_workspace as same_workspace
from pepsicode.core.session import save_session as save_session
from pepsicode.core.session_tree import checkout_entry as checkout_entry
from pepsicode.core.session_tree import copy_session as copy_session
from pepsicode.core.session_tree import prepare_regeneration as prepare_regeneration
from pepsicode.core.session_tree import rebuild_transcript as rebuild_transcript
from pepsicode.core.session_tree import record_messages as record_messages
from pepsicode.core.session_tree import recording_session as recording_session
from pepsicode.core.session_tree import tree_view as tree_view
from pepsicode.core.state import AppState as AppState
from pepsicode.core.state import Store as Store
from pepsicode.core.state import create_app_store as create_app_store
from pepsicode.core.verification import restore_verification_state as restore_verification_state
from pepsicode.core.verification import run_verified_turn as run_verified_turn
from pepsicode.core.verification import snapshot_verification_state as snapshot_verification_state
from pepsicode.hooks import HookContext as HookContext
from pepsicode.hooks import HookEngine as HookEngine
from pepsicode.hooks import HookEvent as HookEvent
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter as AnthropicModelAdapter
from pepsicode.llm.assistant_text import parse_assistant_text as parse_assistant_text
from pepsicode.llm.cost_tracker import CostTracker as CostTracker
from pepsicode.llm.mock_model import MockModelAdapter as MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog as refresh_model_catalog
from pepsicode.llm.model_settings import apply_model_settings as apply_model_settings
from pepsicode.llm.model_settings import image_input_error as image_input_error
from pepsicode.llm.model_settings import model_display_name as model_display_name
from pepsicode.llm.model_settings import model_selection_error as model_selection_error
from pepsicode.llm.model_settings import update_context_window as update_context_window
from pepsicode.llm.provider_setup import probe_provider_setup as probe_provider_setup
from pepsicode.llm.provider_setup import save_provider_setup as save_provider_setup
from pepsicode.llm.providers import PROVIDERS as PROVIDERS
from pepsicode.llm.providers import model_settings_snapshot as model_settings_snapshot
from pepsicode.llm.providers import provider_runtime as provider_runtime
from pepsicode.permissions import PermissionManager as PermissionManager
from pepsicode.tooling import ToolContext as ToolContext
from pepsicode.tooling import ToolRegistry as ToolRegistry
from pepsicode.tools import create_default_tool_registry as create_default_tool_registry
from pepsicode.tui.agent_panel import panel_width as panel_width
from pepsicode.tui.agent_panel import render_agent_panel as render_agent_panel
from pepsicode.tui.agent_panel import render_agent_strip as render_agent_strip
from pepsicode.tui.chrome import ACCENT as ACCENT
from pepsicode.tui.chrome import BOLD as BOLD
from pepsicode.tui.chrome import BORDER as BORDER
from pepsicode.tui.chrome import BRAND_LIME as BRAND_LIME
from pepsicode.tui.chrome import BRAND_LIME_DIM as BRAND_LIME_DIM
from pepsicode.tui.chrome import BRIGHT_CYAN as BRIGHT_CYAN
from pepsicode.tui.chrome import BRIGHT_RED as BRIGHT_RED
from pepsicode.tui.chrome import BRIGHT_WHITE as BRIGHT_WHITE
from pepsicode.tui.chrome import CYAN as CYAN
from pepsicode.tui.chrome import DIM as DIM
from pepsicode.tui.chrome import HIGHLIGHT_BG as HIGHLIGHT_BG
from pepsicode.tui.chrome import ICON_DOT as ICON_DOT
from pepsicode.tui.chrome import ITALIC as ITALIC
from pepsicode.tui.chrome import PLAN_ACCENT as PLAN_ACCENT
from pepsicode.tui.chrome import RESET as RESET
from pepsicode.tui.chrome import SUBTLE as SUBTLE
from pepsicode.tui.chrome import SURFACE_BG as SURFACE_BG
from pepsicode.tui.chrome import TEXT as TEXT
from pepsicode.tui.chrome import TEXT_FAINT as TEXT_FAINT
from pepsicode.tui.chrome import USER_BG as USER_BG
from pepsicode.tui.chrome import YELLOW as YELLOW
from pepsicode.tui.chrome import _cached_terminal_size as _cached_terminal_size
from pepsicode.tui.chrome import center_box_frame as center_box_frame
from pepsicode.tui.chrome import get_permission_prompt_max_scroll_offset as get_permission_prompt_max_scroll_offset
from pepsicode.tui.chrome import paint_row as paint_row
from pepsicode.tui.chrome import render_banner as render_banner
from pepsicode.tui.chrome import render_box as render_box
from pepsicode.tui.chrome import render_divider as render_divider
from pepsicode.tui.chrome import render_footer_bar as render_footer_bar
from pepsicode.tui.chrome import render_panel as render_panel
from pepsicode.tui.chrome import render_permission_prompt as render_permission_prompt
from pepsicode.tui.chrome import render_progress_bar as render_progress_bar
from pepsicode.tui.chrome import render_slash_menu as render_slash_menu
from pepsicode.tui.chrome import render_status_line as render_status_line
from pepsicode.tui.chrome import render_tool_panel as render_tool_panel
from pepsicode.tui.chrome import spinner_char as spinner_char
from pepsicode.tui.chrome import strip_ansi as strip_ansi
from pepsicode.tui.chrome import truncate_path_middle as truncate_path_middle
from pepsicode.tui.chrome import truncate_plain as truncate_plain
from pepsicode.tui.chrome import wrap_text as wrap_text
from pepsicode.tui.clipboard import copy_to_clipboard as copy_to_clipboard
from pepsicode.tui.clipboard_image import read_clipboard_image as read_clipboard_image
from pepsicode.tui.command_picker import CommandOption as CommandOption
from pepsicode.tui.command_picker import CommandPicker as CommandPicker
from pepsicode.tui.command_picker import render_command_picker as render_command_picker
from pepsicode.tui.event_handlers import _clear_selection_state as _clear_selection_state
from pepsicode.tui.event_handlers import _confirm_pending_choice as _confirm_pending_choice
from pepsicode.tui.event_handlers import _copy_selection as _copy_selection
from pepsicode.tui.event_handlers import _handle_command_picker_event as _handle_command_picker_event
from pepsicode.tui.event_handlers import _handle_down_arrow as _handle_down_arrow
from pepsicode.tui.event_handlers import _handle_event as _handle_event
from pepsicode.tui.event_handlers import _handle_feedback_mode_event as _handle_feedback_mode_event
from pepsicode.tui.event_handlers import _handle_normal_mode_event as _handle_normal_mode_event
from pepsicode.tui.event_handlers import _handle_normal_mode_key as _handle_normal_mode_key
from pepsicode.tui.event_handlers import _handle_normal_mode_navigation as _handle_normal_mode_navigation
from pepsicode.tui.event_handlers import _handle_normal_mode_return as _handle_normal_mode_return
from pepsicode.tui.event_handlers import _handle_normal_mode_tab as _handle_normal_mode_tab
from pepsicode.tui.event_handlers import _handle_normal_mode_text as _handle_normal_mode_text
from pepsicode.tui.event_handlers import _handle_normal_mode_wheel as _handle_normal_mode_wheel
from pepsicode.tui.event_handlers import _handle_pending_approval_event as _handle_pending_approval_event
from pepsicode.tui.event_handlers import _handle_pending_approval_key as _handle_pending_approval_key
from pepsicode.tui.event_handlers import _handle_pending_approval_text as _handle_pending_approval_text
from pepsicode.tui.event_handlers import _handle_pending_approval_wheel as _handle_pending_approval_wheel
from pepsicode.tui.event_handlers import _handle_resume_picker_event as _handle_resume_picker_event
from pepsicode.tui.event_handlers import _handle_scrollbar_mouse_event as _handle_scrollbar_mouse_event
from pepsicode.tui.event_handlers import _handle_selection_event as _handle_selection_event
from pepsicode.tui.event_handlers import _handle_up_arrow as _handle_up_arrow
from pepsicode.tui.event_handlers import _is_copy_shortcut as _is_copy_shortcut
from pepsicode.tui.event_handlers import _is_ctrl_c as _is_ctrl_c
from pepsicode.tui.event_handlers import _remove_pending_image as _remove_pending_image
from pepsicode.tui.event_handlers import _screen_to_transcript_cell as _screen_to_transcript_cell
from pepsicode.tui.event_handlers import _scroll_transcript_state as _scroll_transcript_state
from pepsicode.tui.event_handlers import _select_pending_choice as _select_pending_choice
from pepsicode.tui.event_handlers import _selected_text as _selected_text
from pepsicode.tui.event_handlers import _selection_autoscroll_delta as _selection_autoscroll_delta
from pepsicode.tui.event_handlers import (
    _sync_transcript_selection_after_scroll as _sync_transcript_selection_after_scroll,
)
from pepsicode.tui.event_handlers import _tick_selection_autoscroll as _tick_selection_autoscroll
from pepsicode.tui.idle_sharks import IdleSharks as IdleSharks
from pepsicode.tui.idle_sharks import can_render as can_render
from pepsicode.tui.image_input import image_message as image_message
from pepsicode.tui.image_input import pasted_image_path as pasted_image_path
from pepsicode.tui.input import line_edge_offset as line_edge_offset
from pepsicode.tui.input import move_cursor_vertical as move_cursor_vertical
from pepsicode.tui.input import render_input_prompt as render_input_prompt
from pepsicode.tui.input import render_multiline_input as render_multiline_input
from pepsicode.tui.input_dispatch import _enqueue_tty_input as _enqueue_tty_input
from pepsicode.tui.input_dispatch import _execute_tool_shortcut as _execute_tool_shortcut
from pepsicode.tui.input_dispatch import _handle_input as _handle_input
from pepsicode.tui.input_dispatch import _open_command_picker as _open_command_picker
from pepsicode.tui.input_dispatch import _paste_clipboard_image as _paste_clipboard_image
from pepsicode.tui.input_parser import KeyEvent as KeyEvent
from pepsicode.tui.input_parser import MouseEvent as MouseEvent
from pepsicode.tui.input_parser import ParsedInputEvent as ParsedInputEvent
from pepsicode.tui.input_parser import PasteEvent as PasteEvent
from pepsicode.tui.input_parser import TerminalInputDecoder as TerminalInputDecoder
from pepsicode.tui.input_parser import TextEvent as TextEvent
from pepsicode.tui.input_parser import WheelEvent as WheelEvent
from pepsicode.tui.markdown import render_markdownish as render_markdownish
from pepsicode.tui.provider_wizard import ProviderWizard as ProviderWizard
from pepsicode.tui.provider_wizard import create_provider_wizard as create_provider_wizard
from pepsicode.tui.provider_wizard import render_provider_wizard as render_provider_wizard
from pepsicode.tui.provider_wizard import wizard_event as wizard_event
from pepsicode.tui.raw_input import _WIN_SCANCODE_TO_ANSI as _RAW_SCANCODES
from pepsicode.tui.raw_input import _RawModeContext as _RawModeContext
from pepsicode.tui.raw_input import _read_raw_char as _read_raw_char
from pepsicode.tui.raw_input import _read_raw_chunk as _read_raw_chunk
from pepsicode.tui.raw_input import _win_read_one_key as _win_read_one_key
from pepsicode.tui.rendering import _BUSY_SPINNER_INTERVAL as _BUSY_SPINNER_INTERVAL
from pepsicode.tui.rendering import _active_subagent_summary as _active_subagent_summary
from pepsicode.tui.rendering import _anchored_scroll_offset as _anchored_scroll_offset
from pepsicode.tui.rendering import _banner_cache as _render_banner_cache
from pepsicode.tui.rendering import _black_line as _black_line
from pepsicode.tui.rendering import _build_stream_transcript_lines as _build_stream_transcript_lines
from pepsicode.tui.rendering import _busy_phase_label as _busy_phase_label
from pepsicode.tui.rendering import _center_line as _center_line
from pepsicode.tui.rendering import _composer_border_color as _composer_border_color
from pepsicode.tui.rendering import _composer_status_lines as _composer_status_lines
from pepsicode.tui.rendering import _compute_scrollbar as _compute_scrollbar
from pepsicode.tui.rendering import _finished_activity_groups as _finished_activity_groups
from pepsicode.tui.rendering import _footer_cache as _render_footer_cache
from pepsicode.tui.rendering import _home_sharks_enabled as _home_sharks_enabled
from pepsicode.tui.rendering import _home_sharks_tick_due as _home_sharks_tick_due
from pepsicode.tui.rendering import _left_rule_block as _left_rule_block
from pepsicode.tui.rendering import _pad_visible as _pad_visible
from pepsicode.tui.rendering import _paint_line as _paint_line
from pepsicode.tui.rendering import _permission_mode_label as _permission_mode_label
from pepsicode.tui.rendering import _project_transcript_highlights as _project_transcript_highlights
from pepsicode.tui.rendering import _render_activity_header as _render_activity_header
from pepsicode.tui.rendering import _render_composer_block as _render_composer_block
from pepsicode.tui.rendering import _render_footer_cached as _render_footer_cached
from pepsicode.tui.rendering import _render_header_panel as _render_header_panel
from pepsicode.tui.rendering import _render_home_brand as _render_home_brand
from pepsicode.tui.rendering import _render_home_input_card as _render_home_input_card
from pepsicode.tui.rendering import _render_home_screen as _render_home_screen
from pepsicode.tui.rendering import _render_prompt_panel as _render_prompt_panel
from pepsicode.tui.rendering import _render_resume_picker_lines as _render_resume_picker_lines
from pepsicode.tui.rendering import _render_screen as _render_screen
from pepsicode.tui.rendering import _render_stream_header as _render_stream_header
from pepsicode.tui.rendering import _render_stream_input as _render_stream_input
from pepsicode.tui.rendering import _render_stream_screen as _render_stream_screen
from pepsicode.tui.rendering import _render_stream_transcript as _render_stream_transcript
from pepsicode.tui.rendering import _render_usage_status as _render_usage_status
from pepsicode.tui.rendering import _render_user_turn as _render_user_turn
from pepsicode.tui.rendering import _scrollbar_offset_from_y as _scrollbar_offset_from_y
from pepsicode.tui.rendering import _stream_window_rows as _stream_window_rows
from pepsicode.tui.rendering import _style_path as _style_path
from pepsicode.tui.rendering import _tick_busy_spinner as _tick_busy_spinner
from pepsicode.tui.rendering import _toggle_activity_group as _toggle_activity_group
from pepsicode.tui.rendering import _toggle_latest_activity_group as _toggle_latest_activity_group
from pepsicode.tui.rendering import _truncate_frame_lines as _truncate_frame_lines
from pepsicode.tui.rendering import _visible_width as _visible_width
from pepsicode.tui.rendering import _window_stream_transcript as _window_stream_transcript
from pepsicode.tui.screen import FrameRenderer as FrameRenderer
from pepsicode.tui.screen import Selection as Selection
from pepsicode.tui.screen import enter_alternate_screen as enter_alternate_screen
from pepsicode.tui.screen import exit_alternate_screen as exit_alternate_screen
from pepsicode.tui.screen import hide_cursor as hide_cursor
from pepsicode.tui.screen import show_cursor as show_cursor
from pepsicode.tui.screen import slice_columns as slice_columns
from pepsicode.tui.settings_events import _handle_provider_wizard_event as _handle_provider_wizard_event
from pepsicode.tui.settings_events import _handle_settings_picker_event as _handle_settings_picker_event
from pepsicode.tui.settings_events import _open_settings_picker as _open_settings_picker
from pepsicode.tui.settings_picker import PERMISSION_OPTIONS as PERMISSION_OPTIONS
from pepsicode.tui.settings_picker import SettingsPicker as SettingsPicker
from pepsicode.tui.settings_picker import create_permissions_picker as create_permissions_picker
from pepsicode.tui.settings_picker import create_settings_picker as create_settings_picker
from pepsicode.tui.settings_picker import render_settings_picker as render_settings_picker
from pepsicode.tui.state_helpers import AggregatedEditProgress as AggregatedEditProgress
from pepsicode.tui.state_helpers import PendingApproval as PendingApproval
from pepsicode.tui.state_helpers import ScreenState as ScreenState
from pepsicode.tui.state_helpers import TtyAppArgs as TtyAppArgs
from pepsicode.tui.state_helpers import _collect_agent_result as _collect_agent_result
from pepsicode.tui.state_helpers import _drain_tty_hook_notifications as _drain_tty_hook_notifications
from pepsicode.tui.state_helpers import _emit_tty_hook as _emit_tty_hook
from pepsicode.tui.state_helpers import _get_session_stats as _get_session_stats
from pepsicode.tui.state_helpers import _get_visible_commands as _get_visible_commands
from pepsicode.tui.state_helpers import _history_down as _history_down
from pepsicode.tui.state_helpers import _history_up as _history_up
from pepsicode.tui.state_helpers import _initialize_tty_session_permissions as _initialize_tty_session_permissions
from pepsicode.tui.state_helpers import _open_resume_picker as _open_resume_picker
from pepsicode.tui.state_helpers import _push_transcript_entry as _push_transcript_entry
from pepsicode.tui.state_helpers import _restore_model_settings as _restore_model_settings
from pepsicode.tui.state_helpers import _restore_session_into_state as _restore_session_into_state
from pepsicode.tui.state_helpers import _restore_transcript_entry as _restore_transcript_entry
from pepsicode.tui.state_helpers import _resume_session_by_id as _resume_session_by_id
from pepsicode.tui.state_helpers import _session_rows_for_picker as _session_rows_for_picker
from pepsicode.tui.state_helpers import _snapshot_session as _snapshot_session
from pepsicode.tui.state_helpers import _sync_model_settings_state as _sync_model_settings_state
from pepsicode.tui.state_helpers import _ThrottledRenderer as _ThrottledRenderer
from pepsicode.tui.state_helpers import _toggle_sidebar as _toggle_sidebar
from pepsicode.tui.transcript import get_transcript_max_scroll_offset as get_transcript_max_scroll_offset
from pepsicode.tui.transcript import render_tool_activity as render_tool_activity
from pepsicode.tui.transcript import render_transcript as render_transcript
from pepsicode.tui.transcript_state import _FOOTER_LINES as _FOOTER_LINES
from pepsicode.tui.transcript_state import _GAPS as _GAPS
from pepsicode.tui.transcript_state import _HEADER_LINES_ESTIMATE as _HEADER_LINES_ESTIMATE
from pepsicode.tui.transcript_state import _PROMPT_LINES_ESTIMATE as _PROMPT_LINES_ESTIMATE
from pepsicode.tui.transcript_state import _TRANSCRIPT_FRAME_LINES as _TRANSCRIPT_FRAME_LINES
from pepsicode.tui.transcript_state import _apply_tool_result_visual_state as _apply_tool_result_visual_state
from pepsicode.tui.transcript_state import _collapse_tool_entry as _collapse_tool_entry
from pepsicode.tui.transcript_state import _extract_path_from_tool_input as _extract_path_from_tool_input
from pepsicode.tui.transcript_state import _finalize_dangling_running_tools as _finalize_dangling_running_tools
from pepsicode.tui.transcript_state import _finish_tool_entry as _finish_tool_entry
from pepsicode.tui.transcript_state import _format_history as _format_history
from pepsicode.tui.transcript_state import _get_contextual_help as _get_contextual_help
from pepsicode.tui.transcript_state import _get_max_transcript_scroll_offset as _get_max_transcript_scroll_offset
from pepsicode.tui.transcript_state import _get_running_tool_entries as _get_running_tool_entries
from pepsicode.tui.transcript_state import _get_stream_max_scroll_offset as _get_stream_max_scroll_offset
from pepsicode.tui.transcript_state import _get_transcript_body_lines as _get_transcript_body_lines
from pepsicode.tui.transcript_state import _is_file_edit_tool as _is_file_edit_tool
from pepsicode.tui.transcript_state import _jump_transcript_to_edge as _jump_transcript_to_edge
from pepsicode.tui.transcript_state import _mark_running_tools_as_error as _mark_running_tools_as_error
from pepsicode.tui.transcript_state import _mark_unfinished_tools as _mark_unfinished_tools
from pepsicode.tui.transcript_state import _move_pending_approval_selection as _move_pending_approval_selection
from pepsicode.tui.transcript_state import _reset_scroll_if_needed as _reset_scroll_if_needed
from pepsicode.tui.transcript_state import _save_transcript as _save_transcript
from pepsicode.tui.transcript_state import _scroll_pending_approval_by as _scroll_pending_approval_by
from pepsicode.tui.transcript_state import _scroll_transcript_by as _scroll_transcript_by
from pepsicode.tui.transcript_state import _set_tool_entry_collapse_phase as _set_tool_entry_collapse_phase
from pepsicode.tui.transcript_state import _summarize_collapsed_tool_body as _summarize_collapsed_tool_body
from pepsicode.tui.transcript_state import _summarize_tool_input as _summarize_tool_input
from pepsicode.tui.transcript_state import _toggle_pending_approval_expand as _toggle_pending_approval_expand
from pepsicode.tui.transcript_state import _truncate_for_display as _truncate_for_display
from pepsicode.tui.transcript_state import _update_tool_entry as _update_tool_entry
from pepsicode.tui.transcript_state import summarize_tool_input as summarize_tool_input
from pepsicode.tui.transcript_state import summarize_tool_output as summarize_tool_output
from pepsicode.tui.types import TranscriptEntry as TranscriptEntry
from pepsicode.types import ChatMessage as ChatMessage
from pepsicode.types import ModelAdapter as ModelAdapter
from pepsicode.types import StreamToken as StreamToken
from pepsicode.usage import usage_snapshot as usage_snapshot
from pepsicode.version import DISPLAY_VERSION as DISPLAY_VERSION
from pepsicode.workspace import resolve_tool_path as resolve_tool_path

# Keep the original annotated bindings and the shared terminal-size cache.
_WIN_SCANCODE_TO_ANSI: dict[int, str] = _RAW_SCANCODES
_banner_cache: dict[str, tuple[tuple, str]] = _render_banner_cache
_footer_cache: dict[str, tuple[tuple, str]] = _render_footer_cache
_get_terminal_size = _cached_terminal_size
del _RAW_SCANCODES, _render_banner_cache, _render_footer_cache


def _session_memory(cwd: str) -> Any:
    """Return the process memory manager, creating the file-backed default."""
    from pepsicode.context.memory import create_memory_manager

    return create_memory_manager(cwd)


def run_tty_app(
    *,
    runtime: dict | None,
    tools: ToolRegistry,
    model: ModelAdapter,
    messages: list[ChatMessage],
    cwd: str,
    permissions: PermissionManager,
    resume_session: str | None = None,
    list_sessions_only: bool = False,
    cost_tracker: CostTracker | None = None,
    trace_manager: Any | None = None,
    hook_engine: HookEngine | None = None,
    memory: Any | None = None,
) -> list[ChatMessage]:
    """Event-driven full-screen TTY application, ported from the TypeScript version.

    Args:
        resume_session: Session ID to resume, or "latest" for most recent
        list_sessions_only: If True, print session list and exit
        cost_tracker: Shared cost tracker (reused for sub-agent token tracking)
        trace_manager: Shared trace manager for sub-agent observability
    """

    context_manager = None
    if runtime:
        from pepsicode.context.context_manager import ContextManager

        context_manager = ContextManager(model=runtime.get("model", "default"))
        update_context_window(runtime, context_manager)
        if hasattr(model, "summarize"):
            context_manager.summarizer = model.summarize

    args = TtyAppArgs(
        runtime=runtime,
        tools=tools,
        model=model,
        messages=messages,
        cwd=cwd,
        permissions=permissions,
        context_manager=context_manager,
        cost_tracker=cost_tracker,
        trace_manager=trace_manager,
        hook_engine=hook_engine,
        memory=memory if memory is not None else _session_memory(cwd),
    )

    # Session initialization
    session: SessionData | None = None

    if list_sessions_only:
        sessions = list_sessions()
        print(format_session_list(sessions))
        return messages

    if resume_session:
        if resume_session == "latest":
            session = get_latest_session(workspace=str(Path(cwd).resolve()))
            if session:
                print(format_session_resume(session))
            else:
                print("No previous session found for this workspace.")
        else:
            session = load_session(resume_session)
            if not session:
                print(f"Session '{resume_session}' not found.")
                return messages
            if not same_workspace(cwd, session.workspace):
                print(f"Session belongs to {session.workspace}. Change to that directory before resuming it.")
                return messages
            print(format_session_resume(session))
    else:
        # Check for existing session in current workspace
        session = get_latest_session(workspace=str(Path(cwd).resolve()))
        if session:
            if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
                print(f"Previous session found: {session.session_id[:8]}")
            print("Use --resume to continue, or starting fresh session.")
            session = None

    fresh_session = session is None
    if session is None:
        session = create_new_session(workspace=str(Path(cwd).resolve()))

    _initialize_tty_session_permissions(permissions, session, fresh=fresh_session)
    restore_verification_state(args.tools, args.runtime, session.verification_state, session.messages)
    _restore_model_settings(args, session)

    # Initialize AppState store (Zustand-style)
    app_state_store = create_app_store(
        {
            "session_id": session.session_id,
            "workspace": cwd,
            "model": runtime.get("model", "unknown") if runtime else "unknown",
        }
    )

    # Initialize CostTracker -- reuse the one provided by the caller (so
    # sub-agent token usage recorded via the Task tool is visible) or create a
    # fresh one for this session.
    cost_tracker = args.cost_tracker or CostTracker()

    state = ScreenState(
        history=load_history_entries(),
        session=session,
        autosave=AutosaveManager(session),
        app_state=app_state_store,
        cost_tracker=cost_tracker,
    )
    state.history_index = len(state.history)

    if args.runtime and not isinstance(args.model, MockModelAdapter):
        problem = model_selection_error(args.runtime)
        if problem:
            _open_settings_picker(args, state, "model", notice=problem)

    # Restore session state if resuming
    if session.messages:
        if not session.transcript_entries:
            rebuild_transcript(session)
        # Restore messages
        args.messages.clear()
        args.messages.extend(cast(list[ChatMessage], session.messages))

        # Restore transcript entries
        for entry_data in session.transcript_entries:
            entry = _restore_transcript_entry(entry_data)
            state.transcript.append(entry)

        print(f"Restored {len(session.messages)} messages, {len(state.transcript)} transcript entries.")
        _emit_tty_hook(
            args,
            HookEvent.SESSION_RESUME,
            data={"session_id": session.session_id, "message_count": len(session.messages)},
        )
        _drain_tty_hook_notifications(args, state)

    _drain_tty_hook_notifications(args, state)

    # Wire up permission prompt handler
    approval_event = threading.Event()
    approval_result: dict[str, Any] = {}

    def _permission_prompt_handler(request: dict[str, Any]) -> dict[str, Any]:
        from pepsicode.execution.runtime import current_scope

        nonlocal approval_result
        scope = current_scope()
        approval_event.clear()
        state.pending_approval = PendingApproval(
            request=request,
            resolve=lambda r: None,
        )
        # Signal the main thread's throttled renderer to show the approval UI.
        # Do NOT call _render_screen() here -- we're on the agent thread and
        # writing to stdout concurrently with the main thread would corrupt
        # the terminal display.  request() only sets a pending flag; the main
        # event loop's next flush() will do the actual render safely.
        rerender()
        try:
            while not approval_event.wait(0.05):
                if scope:
                    scope.check_cancelled()
                if state.cancellation_event.is_set():
                    return {"decision": "deny_once"}
            if scope:
                scope.check_cancelled()
            if state.cancellation_event.is_set():
                return {"decision": "deny_once"}
            return approval_result.copy()
        finally:
            state.pending_approval = None
            rerender()

    original_permission_prompt = permissions.prompt
    permissions.prompt = _permission_prompt_handler

    # Coalesce streaming updates to at most 30 fps.
    throttled = _ThrottledRenderer(lambda: _render_screen(args, state))

    def rerender() -> None:
        throttled.request()

    input_decoder = TerminalInputDecoder()
    should_exit = False
    # Autosave throttle: check at most every ~2 seconds, not every 20ms
    _autosave_counter = 0
    _AUTOSAVE_CHECK_INTERVAL = 100  # iterations (~2s at 20ms polling)

    # Set console to UTF-8 on Windows before any render -- avoids garbled
    # CJK on Chinese/Japanese systems where the default code page may be
    # 936/932 (the _RawModeContext also sets this, but enters AFTER the
    # first _render_screen call).
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except (OSError, AttributeError, ImportError) as error:
            logging.getLogger(__name__).debug("Windows console output encoding setup failed (%s)", type(error).__name__)

    enter_alternate_screen()
    hide_cursor()

    # On Unix, listen for SIGWINCH so terminal resizes are picked up
    # immediately rather than waiting for the 0.5s cache TTL.
    # signal.signal() can only be called from the main thread.
    _prev_sigwinch = None
    if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
        import signal as _signal

        from pepsicode.tui.chrome import invalidate_terminal_size_cache

        def _on_sigwinch(_signum: int, _frame: Any) -> None:
            invalidate_terminal_size_cache()
            throttled.request()

        try:
            _prev_sigwinch = _signal.signal(_signal.SIGWINCH, _on_sigwinch)
        except (OSError, ValueError):
            # Couldn't set signal handler (e.g. not main thread despite check)
            _prev_sigwinch = None

    try:
        _render_screen(args, state)
        last_terminal_size = _get_terminal_size()
        last_agent_state = None

        with _RawModeContext():
            while not should_exit:
                if state.session:
                    todos = state.session.task_control.get("todos", [])
                    todo_sig = tuple((item.get("id"), item.get("status"), item.get("content")) for item in todos)
                    agent_state = (
                        state.session.session_id,
                        state.session.agent_traces.sequence,
                        todo_sig,
                        int(time.monotonic()) if state.is_busy and state.session.agent_traces.has_records() else 0,
                    )
                    if agent_state != last_agent_state:
                        last_agent_state = agent_state
                        rerender()
                terminal_size = _get_terminal_size()
                if terminal_size != last_terminal_size:
                    last_terminal_size = terminal_size
                    rerender()
                # Autosave check (throttled)
                _autosave_counter += 1
                if state.autosave and _autosave_counter >= _AUTOSAVE_CHECK_INTERVAL:
                    _autosave_counter = 0
                    _snapshot_session(args, state)
                    state.autosave.save_if_needed()

                # Check if background agent thread completed
                if _collect_agent_result(args, state):
                    plan_followup = args.permissions.consume_plan_followup()
                    if state.session:
                        state.session.access_mode = args.permissions.access_mode.value
                        state.session.permission_mode = args.permissions.mode.value
                        state.session.plan_file_path = args.permissions.plan_file_path
                        if state.autosave:
                            state.autosave.mark_dirty()
                    if plan_followup and not state.is_busy:
                        _handle_input(args, state, rerender, submitted_raw_input=plan_followup)

                if _tick_busy_spinner(state, time.monotonic()):
                    rerender()
                if _home_sharks_tick_due(args, state, time.monotonic()):
                    rerender()
                if _tick_selection_autoscroll(args, state, time.monotonic()):
                    rerender()

                # Read raw input
                if sys.platform == "win32":
                    import msvcrt

                    if not msvcrt.kbhit():
                        # Flush any deferred renders during idle
                        throttled.flush()
                        time.sleep(0.05)  # raised from 0.02 to 0.05 to lower CPU usage
                        continue
                    # Use _win_read_one_key to translate special keys
                    chunk = ""
                    while True:
                        ch = _win_read_one_key()
                        if not ch:
                            break
                        chunk += ch
                else:
                    import select

                    _fd = sys.stdin.fileno()
                    ready, _, _ = select.select([_fd], [], [], 0.05)
                    if not ready:
                        # Flush any deferred renders during idle
                        throttled.flush()
                        continue
                    # Use os.read() to bypass Python's TextIOWrapper/
                    # BufferedReader which can block on partial UTF-8
                    # sequences in raw mode.
                    _raw = os.read(_fd, 4096)
                    if not _raw:
                        should_exit = True
                        continue
                    # Drain any remaining bytes without blocking
                    while True:
                        ready2, _, _ = select.select([_fd], [], [], 0)
                        if not ready2:
                            break
                        _more = os.read(_fd, 4096)
                        if not _more:
                            break
                        _raw += _more
                    chunk = _raw

                if not chunk:
                    continue

                for event in input_decoder.feed(chunk):
                    try:
                        _handle_event(args, state, event, rerender, approval_event, approval_result)
                    except SystemExit:
                        should_exit = True
                        break
                    except Exception as e:
                        # Log the event-handling error but keep the main loop running
                        logging.debug("Event handling error: %s", e, exc_info=True)

                # Ensure the final state after processing all events is visible
                throttled.flush()

    finally:
        if state.is_busy:
            state.cancellation_event.set()
            approval_event.set()
            if state.agent_thread is not None:
                state.agent_thread.join(timeout=2)
        _collect_agent_result(args, state)
        # Restore previous SIGWINCH handler on Unix
        if _prev_sigwinch is not None and sys.platform != "win32":
            import signal as _signal

            _signal.signal(_signal.SIGWINCH, _prev_sigwinch)

        show_cursor()
        exit_alternate_screen()
        permissions.prompt = original_permission_prompt

        # Final session save
        if state.session:
            _snapshot_session(args, state)

            # Force save
            if state.autosave:
                state.autosave.force_save()
            else:
                save_session(state.session)

            _emit_tty_hook(
                args,
                HookEvent.SESSION_SAVE,
                data={"session_id": state.session.session_id, "message_count": len(args.messages)},
            )

            if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
                print(
                    f"\nSession saved: {state.session.session_id[:8]} "
                    f"(resume with: python -m pepsicode.main --resume {state.session.session_id})"
                )

    return args.messages
