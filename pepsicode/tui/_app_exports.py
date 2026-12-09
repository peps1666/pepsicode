"""Historical names exported through pepsicode.tui.app."""

# ruff: noqa: F401

from __future__ import annotations

import random
import struct
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import (
    dataclass,
    field,
    replace,
)
from functools import lru_cache, partial
from itertools import groupby
from pathlib import Path
from queue import Empty, SimpleQueue

from pepsicode.agents.status import format_trace_view, session_trace_view
from pepsicode.branding import terminal_mark
from pepsicode.cli.cli_commands import (
    expand_prompt_command,
    find_matching_slash_commands,
    get_slash_commands,
    try_handle_local_command,
)
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut
from pepsicode.cli.model_commands import update_session_model_settings
from pepsicode.context.context_manager import ContextManager
from pepsicode.context.history import load_history_entries, save_history_entries
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn_stream
from pepsicode.core.background_tasks import list_background_tasks
from pepsicode.core.input_queue import InputMode, TurnInputQueue
from pepsicode.core.session import (
    AutosaveManager,
    SessionData,
    SessionMetadata,
    create_new_session,
    delete_session,
    format_session_list,
    format_session_resume,
    get_latest_session,
    list_sessions,
    load_session,
    same_workspace,
)
from pepsicode.core.session_tree import (
    checkout_entry,
    copy_session,
    prepare_regeneration,
    rebuild_transcript,
    record_messages,
    recording_session,
    tree_view,
)
from pepsicode.core.state import (
    AppState,
    Store,
    create_app_store,
)
from pepsicode.core.verification import (
    restore_verification_state,
    run_verified_turn,
    snapshot_verification_state,
)
from pepsicode.hooks import HookContext
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.assistant_text import parse_assistant_text
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import (
    apply_model_settings,
    image_input_error,
    model_display_name,
    model_selection_error,
)
from pepsicode.llm.provider_setup import probe_provider_setup, save_provider_setup
from pepsicode.llm.providers import (
    PROVIDERS,
    model_settings_snapshot,
    provider_runtime,
)
from pepsicode.tooling import ToolContext
from pepsicode.tools import create_default_tool_registry
from pepsicode.tui.agent_panel import (
    panel_width,
    render_agent_panel,
    render_agent_strip,
)
from pepsicode.tui.chrome import (
    ACCENT,
    BOLD,
    BORDER,
    BRAND_LIME,
    BRAND_LIME_DIM,
    BRIGHT_CYAN,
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
    USER_BG,
    YELLOW,
    center_box_frame,
    get_permission_prompt_max_scroll_offset,
    pad_plain,
    paint_row,
    render_banner,
    render_box,
    render_divider,
    render_footer_bar,
    render_panel,
    render_permission_prompt,
    render_progress_bar,
    render_slash_menu,
    render_status_line,
    render_tool_panel,
    spinner_char,
    string_display_width,
    strip_ansi,
    truncate_path_middle,
    truncate_plain,
    wrap_text,
)
from pepsicode.tui.clipboard import copy_to_clipboard
from pepsicode.tui.clipboard_image import read_clipboard_image
from pepsicode.tui.command_picker import (
    CommandOption,
    CommandPicker,
    render_command_picker,
)
from pepsicode.tui.idle_sharks import IdleSharks, can_render
from pepsicode.tui.image_input import image_message, pasted_image_path
from pepsicode.tui.input import (
    line_edge_offset,
    move_cursor_vertical,
    render_input_prompt,
    render_multiline_input,
)
from pepsicode.tui.input_parser import (
    KeyEvent,
    MouseEvent,
    ParsedInputEvent,
    PasteEvent,
    TextEvent,
    WheelEvent,
)
from pepsicode.tui.markdown import render_markdownish
from pepsicode.tui.provider_wizard import (
    ProviderWizard,
    create_provider_wizard,
    render_provider_wizard,
    wizard_event,
)
from pepsicode.tui.screen import (
    FrameRenderer,
    Selection,
    slice_columns,
)
from pepsicode.tui.settings_picker import (
    PERMISSION_OPTIONS,
    SettingsPicker,
    create_permissions_picker,
    create_settings_picker,
    render_settings_picker,
)
from pepsicode.tui.transcript import (
    get_transcript_max_scroll_offset,
    render_tool_activity,
    render_transcript,
)
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import StreamToken
from pepsicode.usage import usage_snapshot
from pepsicode.version import DISPLAY_VERSION
from pepsicode.workspace import resolve_tool_path

from .commands import (
    _enqueue_tty_input,
    _execute_tool_shortcut,
    _format_history,
    _get_visible_commands,
    _open_command_picker,
    _paste_clipboard_image,
    _remember_history,
    _save_transcript,
    _toggle_sidebar,
)
from .events import (
    _confirm_pending_choice,
    _handle_command_picker_event,
    _handle_down_arrow,
    _handle_event,
    _handle_feedback_mode_event,
    _handle_normal_mode_event,
    _handle_normal_mode_key,
    _handle_normal_mode_navigation,
    _handle_normal_mode_return,
    _handle_normal_mode_tab,
    _handle_normal_mode_text,
    _handle_normal_mode_wheel,
    _handle_pending_approval_event,
    _handle_pending_approval_key,
    _handle_pending_approval_text,
    _handle_pending_approval_wheel,
    _handle_provider_wizard_event,
    _handle_resume_picker_event,
    _handle_settings_picker_event,
    _handle_up_arrow,
    _history_down,
    _history_up,
    _is_copy_shortcut,
    _is_ctrl_c,
    _move_pending_approval_selection,
    _open_resume_picker,
    _open_settings_picker,
    _remove_pending_image,
    _resume_session_by_id,
    _scroll_pending_approval_by,
    _select_pending_choice,
    _session_rows_for_picker,
    _toggle_pending_approval_expand,
)
from .legacy_renderer import (
    _FOOTER_LINES,
    _GAPS,
    _HEADER_LINES_ESTIMATE,
    _PROMPT_LINES_ESTIMATE,
    _TRANSCRIPT_FRAME_LINES,
    _banner_cache,
    _footer_cache,
    _get_contextual_help,
    _get_transcript_body_lines,
    _render_footer_cached,
    _render_header_panel,
    _render_prompt_panel,
)
from .selection import (
    _clear_selection_state,
    _copy_selection,
    _get_max_transcript_scroll_offset,
    _handle_scrollbar_mouse_event,
    _handle_selection_event,
    _jump_transcript_to_edge,
    _project_transcript_highlights,
    _screen_to_transcript_cell,
    _scroll_transcript_by,
    _scroll_transcript_state,
    _scrollbar_offset_from_y,
    _selected_text,
    _selection_autoscroll_delta,
    _sync_transcript_selection_after_scroll,
    _toggle_activity_group,
)
from .state import (
    AggregatedEditProgress,
    PendingApproval,
    ScreenState,
    _apply_tool_result_visual_state,
    _collapse_tool_entry,
    _complete_input_write,
    _drain_tty_hook_notifications,
    _finalize_dangling_running_tools,
    _finish_tool_entry,
    _flush_stream_fragments,
    _get_running_tool_entries,
    _get_session_stats,
    _initialize_tty_session_permissions,
    _mark_running_tools_as_error,
    _mark_unfinished_tools,
    _merge_stream_fragments,
    _push_transcript_entry,
    _queue_ui_write,
    _reset_scroll_if_needed,
    _restore_model_settings,
    _restore_session_into_state,
    _restore_transcript_entry,
    _set_tool_entry_collapse_phase,
    _stream_entry,
    _StreamLayout,
    _summarize_collapsed_tool_body,
    _sync_model_settings_state,
    _sync_transcript_index,
    _update_tool_entry,
)
from .stream_renderer import (
    _BUSY_SPINNER_INTERVAL,
    _active_subagent_summary,
    _anchored_scroll_offset,
    _black_line,
    _build_stream_transcript_lines,
    _busy_phase_label,
    _center_line,
    _composer_border_color,
    _composer_status_lines,
    _compute_scrollbar,
    _draw_home_foreground,
    _finished_activity_groups,
    _get_stream_max_scroll_offset,
    _home_sharks_animating,
    _home_sharks_enabled,
    _home_sharks_tick_due,
    _layout_stream_transcript,
    _left_rule_block,
    _pad_visible,
    _paint_line,
    _permission_mode_label,
    _render_active_stream_entry,
    _render_activity_header,
    _render_cached_stream_entry,
    _render_composer_block,
    _render_home_brand,
    _render_home_input_card,
    _render_home_screen,
    _render_resume_picker_lines,
    _render_stream_entry,
    _render_stream_header,
    _render_stream_input,
    _render_stream_screen,
    _render_stream_transcript,
    _render_usage_status,
    _render_user_turn,
    _screen_trace_view,
    _stream_entry_lines,
    _stream_transcript_blocks,
    _stream_window_rows,
    _streaming_fence_overflows,
    _style_path,
    _tick_busy_spinner,
    _toggle_latest_activity_group,
    _truncate_frame_lines,
    _visible_width,
    _window_stream_transcript,
)
from .terminal_io import _WIN_SCANCODE_TO_ANSI, _win_read_one_key
from .turn_runner import (
    _extract_path_from_tool_input,
    _is_file_edit_tool,
    _restore_returned_inputs,
    _summarize_tool_input,
    _truncate_for_display,
    summarize_tool_input,
    summarize_tool_output,
)
