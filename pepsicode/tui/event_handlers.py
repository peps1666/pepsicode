"""TUI input events, modal navigation and text selection."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from pepsicode.agents.status import format_trace_view, session_trace_view
from pepsicode.core.input_queue import InputMode
from pepsicode.core.session import delete_session
from pepsicode.tui.chrome import strip_ansi
from pepsicode.tui.image_input import pasted_image_path
from pepsicode.tui.input import line_edge_offset, move_cursor_vertical
from pepsicode.tui.input_dispatch import _enqueue_tty_input, _paste_clipboard_image
from pepsicode.tui.input_parser import KeyEvent, MouseEvent, ParsedInputEvent, PasteEvent, TextEvent, WheelEvent
from pepsicode.tui.rendering import (
    _scrollbar_offset_from_y,
    _stream_window_rows,
    _toggle_activity_group,
    _toggle_latest_activity_group,
)
from pepsicode.tui.screen import Selection, slice_columns
from pepsicode.tui.settings_events import _handle_provider_wizard_event, _handle_settings_picker_event
from pepsicode.tui.state_helpers import (
    ScreenState,
    TtyAppArgs,
    _get_visible_commands,
    _history_down,
    _history_up,
    _push_transcript_entry,
    _resume_session_by_id,
    _session_rows_for_picker,
    _toggle_sidebar,
)
from pepsicode.tui.transcript_state import (
    _jump_transcript_to_edge,
    _move_pending_approval_selection,
    _scroll_pending_approval_by,
    _scroll_transcript_by,
    _toggle_pending_approval_expand,
)


def _handle_command_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from pepsicode.tui import app

    picker = state.command_picker
    if picker is None:
        return
    if isinstance(event, WheelEvent):
        delta = -1 if event.direction == "up" else 1
    elif isinstance(event, KeyEvent) and event.name in {"up", "down", "pageup", "pagedown"}:
        delta = {"up": -1, "down": 1, "pageup": -8, "pagedown": 8}[event.name]
    elif isinstance(event, KeyEvent) and event.name == "escape":
        state.command_picker = None
        rerender()
        return
    elif isinstance(event, KeyEvent) and event.name == "return" and picker.options:
        option = picker.options[picker.selected]
        state.command_picker = None
        if option.draft:
            state.input, state.cursor_offset = option.value, len(option.value)
        else:
            app._handle_input(args, state, rerender, option.value)
        rerender()
        return
    else:
        return
    if picker.options:
        picker.selected = max(0, min(len(picker.options) - 1, picker.selected + delta))
    rerender()


def _handle_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Process a single parsed input event.

    Routes the event to the appropriate handler based on current state:
    - Ctrl+C: Copy a selection, stop the current task, or confirm idle exit
    - Pending approval: Handle permission dialog input
    - Normal mode: Handle input, navigation, and commands

    Args:
        args: Application arguments (tools, model, permissions)
        state: Current screen state
        event: Parsed input event from terminal
        rerender: Function to trigger screen redraw
        approval_event: Threading event for approval synchronization
        approval_result: Dict to store approval decision
    """
    from pepsicode.tui import app

    is_interrupt = _is_ctrl_c(event)
    if not is_interrupt:
        state.exit_requested_at = None
    if _handle_selection_event(state, event, rerender, args=args):
        state.exit_requested_at = None
        return
    if is_interrupt:
        if state.is_busy:
            state.cancellation_event.set()
            state.exit_requested_at = None
            state.status = "Stopping current task..."
            rerender()
            return
        now = app.time.monotonic()
        if state.exit_requested_at is not None and now - state.exit_requested_at <= 2:
            raise SystemExit(0)
        state.exit_requested_at = now
        rerender()
        return

    if isinstance(event, PasteEvent):
        # Pasted controls must never submit a message, approve a tool, or select
        # a slash command. Keep newlines and tabs as part of the draft.
        text = "".join(char for char in event.text if char >= " " or char in "\n\t")
        if state.pending_approval is not None:
            if state.pending_approval.feedback_mode:
                state.pending_approval.feedback_input += text.replace("\n", " ")
        elif state.provider_wizard is not None:
            _handle_provider_wizard_event(args, state, TextEvent(text.strip(), False, False), rerender)
        elif state.settings_picker is None and state.command_picker is None and state.resume_picker_sessions is None:
            try:
                image = pasted_image_path(text, args.cwd)
            except ValueError as error:
                state.status = str(error)
                rerender()
                return
            if image is not None:
                state.pending_images.append(image)
                state.status = f"Image attached ({len(state.pending_images)}); type a message and press Enter"
            else:
                state.input = state.input[: state.cursor_offset] + text + state.input[state.cursor_offset :]
                state.cursor_offset += len(text)
        rerender()
        return

    # ---------- Pending approval mode ----------
    # Capture locally to avoid TOCTOU -- the agent thread may clear
    # state.pending_approval between our check and the handler's use.
    pending = state.pending_approval
    if pending is not None:
        _handle_pending_approval_event(state, pending, event, rerender, approval_event, approval_result)
        return

    if state.resume_picker_sessions is not None:
        _handle_resume_picker_event(args, state, event, rerender)
        return

    # ---------- Normal mode ----------
    _handle_normal_mode_event(args, state, event, rerender)


# ---------------------------------------------------------------------------
# Pending approval event handlers
# ---------------------------------------------------------------------------


def _handle_resume_picker_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
) -> None:
    sessions = state.resume_picker_sessions or []
    if not sessions:
        state.resume_picker_sessions = None
        state.resume_picker_index = 0
        state.status = None
        rerender()
        return

    if isinstance(event, KeyEvent):
        if event.name == "escape":
            state.resume_picker_sessions = None
            state.resume_picker_index = 0
            state.status = "Resume cancelled"
            rerender()
            return
        if event.name == "up":
            state.resume_picker_index = max(0, state.resume_picker_index - 1)
            rerender()
            return
        if event.name == "down":
            state.resume_picker_index = min(len(sessions) - 1, state.resume_picker_index + 1)
            rerender()
            return
        if event.name == "pageup":
            state.resume_picker_index = max(0, state.resume_picker_index - 8)
            rerender()
            return
        if event.name == "pagedown":
            state.resume_picker_index = min(len(sessions) - 1, state.resume_picker_index + 8)
            rerender()
            return
        if event.name == "return":
            selected = sessions[state.resume_picker_index]
            _resume_session_by_id(args, state, selected.session_id)
            rerender()
            return

    if isinstance(event, WheelEvent):
        delta = -1 if event.direction == "up" else 1
        state.resume_picker_index = max(0, min(len(sessions) - 1, state.resume_picker_index + delta))
        rerender()
        return

    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "d":
        selected = sessions[state.resume_picker_index]
        if delete_session(selected.session_id):
            sessions = _session_rows_for_picker(args.cwd)
            if not sessions:
                state.resume_picker_sessions = None
                state.resume_picker_index = 0
                state.status = "Deleted session; no saved sessions remain."
            else:
                state.resume_picker_sessions = sessions
                state.resume_picker_index = min(state.resume_picker_index, len(sessions) - 1)
                state.status = f"Deleted session {selected.session_id[:8]}"
        else:
            state.status = f"Could not delete session {selected.session_id[:8]}"
        rerender()


def _handle_pending_approval_event(
    state: ScreenState,
    pending: Any,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Handle input events while a permission approval is pending.

    ``pending`` is captured by the caller to avoid TOCTOU races with the
    agent thread (which may set ``state.pending_approval = None`` after an
    approval event is signalled).
    """
    if pending.feedback_mode:
        _handle_feedback_mode_event(state, event, rerender, approval_event, approval_result)
        return

    if isinstance(event, KeyEvent):
        if _handle_pending_approval_key(state, event, rerender, approval_event, approval_result):
            return

    if isinstance(event, TextEvent) and not event.ctrl:
        if _handle_pending_approval_text(state, event, rerender, approval_event, approval_result):
            return

    if isinstance(event, WheelEvent):
        if _handle_pending_approval_wheel(state, event, rerender):
            return


def _handle_pending_approval_key(
    state: ScreenState,
    event: KeyEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> bool:
    """Handle key events during pending approval. Returns True if handled."""
    pending = state.pending_approval
    if pending is None:
        return False

    if event.name == "escape":
        approval_result.clear()
        approval_result["decision"] = "deny_once"
        approval_event.set()
        rerender()
        return True

    if event.name == "return":
        _confirm_pending_choice(state, rerender, approval_event, approval_result)
        return True

    if event.name == "up" and _move_pending_approval_selection(state, -1):
        rerender()
        return True

    if event.name == "down" and _move_pending_approval_selection(state, 1):
        rerender()
        return True

    if event.name == "pageup" and _scroll_pending_approval_by(state, -5):
        rerender()
        return True

    if event.name == "pagedown" and _scroll_pending_approval_by(state, 5):
        rerender()
        return True

    if event.ctrl and event.name == "o" and _toggle_pending_approval_expand(state):
        rerender()
        return True

    # Digit keys for choices
    choices = pending.request.get("choices", [])
    for choice in choices:
        if event.name == choice.get("key"):
            _select_pending_choice(state, choice, rerender, approval_event, approval_result)
            return True

    return False


def _handle_pending_approval_text(
    state: ScreenState,
    event: TextEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> bool:
    """Handle text events during pending approval. Returns True if handled."""
    pending = state.pending_approval
    if pending is None:
        return False

    if event.text == "v" and _toggle_pending_approval_expand(state):
        rerender()
        return True

    # Check digit keys for choices
    choices = pending.request.get("choices", [])
    for choice in choices:
        if event.text == choice.get("key"):
            _select_pending_choice(state, choice, rerender, approval_event, approval_result)
            return True

    return False


def _handle_pending_approval_wheel(
    state: ScreenState,
    event: WheelEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle wheel events during pending approval for scrolling. Returns True if handled."""
    delta = -3 if event.direction == "up" else 3
    if _scroll_pending_approval_by(state, delta):
        rerender()
        return True
    return False


def _confirm_pending_choice(
    state: ScreenState,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Confirm the selected permission choice."""
    pending = state.pending_approval
    if pending is None:
        return
    choices = pending.request.get("choices", [])

    if choices and 0 <= pending.selected_choice_index < len(choices):
        choice = choices[pending.selected_choice_index]
        _select_pending_choice(state, choice, rerender, approval_event, approval_result)
    else:
        approval_result.clear()
        approval_result["decision"] = "allow_once"
        approval_event.set()
        rerender()


def _select_pending_choice(
    state: ScreenState,
    choice: dict,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Select a permission choice and resolve."""
    pending = state.pending_approval
    decision = choice.get("decision", "allow_once")

    if pending is None:
        return

    if decision == "deny_with_feedback":
        pending.feedback_mode = True
        pending.feedback_input = ""
        rerender()
        return

    approval_result.clear()
    approval_result["decision"] = decision
    approval_event.set()
    rerender()


# ---------------------------------------------------------------------------
# Normal mode event handlers
# ---------------------------------------------------------------------------


def _handle_normal_mode_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
) -> None:
    """Handle input events in normal mode (no pending approval)."""
    if state.provider_wizard is not None:
        _handle_provider_wizard_event(args, state, event, rerender)
        return
    if state.command_picker is not None:
        _handle_command_picker_event(args, state, event, rerender)
        return
    if state.settings_picker is not None:
        _handle_settings_picker_event(args, state, event, rerender)
        return
    visible_commands = _get_visible_commands(state.input, getattr(args, "cwd", None))

    if isinstance(event, KeyEvent):
        if _handle_normal_mode_key(args, state, event, visible_commands, rerender):
            return
    elif isinstance(event, TextEvent):
        if _handle_normal_mode_text(args, state, event, visible_commands, rerender):
            return
    elif isinstance(event, WheelEvent):
        if _handle_normal_mode_wheel(args, state, event, rerender):
            return


def _handle_normal_mode_key(
    args: TtyAppArgs,
    state: ScreenState,
    event: KeyEvent,
    visible_commands: list,
    rerender: Callable[[], None],
) -> bool:
    """Handle key events in normal mode. Returns True if handled."""
    if event.ctrl and event.name == "b":
        state.status = _toggle_sidebar(state)
        rerender()
        return True
    if event.ctrl and event.name == "g":
        _remove_pending_image(state, rerender)
        return True
    if event.ctrl and event.name == "v":
        _paste_clipboard_image(state, rerender)
        return True
    if event.ctrl and event.name in {"a", "e", "u", "p", "n"}:
        return _handle_normal_mode_text(
            args, state, TextEvent(text=event.name, ctrl=True, meta=event.meta), visible_commands, rerender
        )
    # Shift+Enter / Ctrl+Enter / Ctrl+J / idle Alt+Enter -> insert newline
    if (event.name == "return" and (event.shift or event.ctrl or (event.meta and not state.is_busy))) or (
        event.ctrl and event.name == "j"
    ):
        state.input = state.input[: state.cursor_offset] + "\n" + state.input[state.cursor_offset :]
        state.cursor_offset += 1
        state.selected_slash_index = 0
        state.history_index = len(state.history)
        rerender()
        return True
    # Return -> submit input or select slash command
    if event.name == "return":
        _handle_normal_mode_return(
            args, state, visible_commands, rerender, input_mode="follow_up" if event.meta else "steer"
        )
        return True

    if event.name == "up" and event.meta and state.pending_inputs:
        state.input_queue.remove(state.pending_inputs[-1]["id"])
        if state.returned_inputs:
            state.input = "\n\n".join([*state.returned_inputs, *([state.input] if state.input else [])])
            state.returned_inputs = []
            state.cursor_offset = len(state.input)
        rerender()
        return True

    # Tab -> autocomplete slash command
    if event.name == "tab" and visible_commands:
        _handle_normal_mode_tab(state, visible_commands, rerender)
        return True

    # Plain Tab switches between planning and normal work without submitting
    # the draft or approving a plan. Slash commands retain their completion.
    if event.name == "tab" and not event.ctrl and not event.meta:
        if state.is_busy or state.input.lstrip().startswith("/"):
            return True
        try:
            if args.permissions.is_plan_mode:
                args.permissions.leave_plan_mode()
                state.status = "Build mode · plan not approved"
            else:
                args.permissions.enter_plan_mode()
                state.status = "Plan mode"
            if state.session:
                state.session.access_mode = args.permissions.access_mode.value
                state.session.permission_mode = args.permissions.mode.value
                state.session.plan_file_path = args.permissions.plan_file_path
                if state.autosave:
                    state.autosave.mark_dirty()
        except (OSError, RuntimeError) as error:
            state.status = f"Unable to switch mode: {error}"
        rerender()
        return True

    # Navigation and editing keys
    if _handle_normal_mode_navigation(state, event, rerender):
        return True

    # Ctrl-O -> fold/unfold the latest finished turn's activity
    if event.ctrl and event.name == "o":
        if _toggle_latest_activity_group(state):
            rerender()
        return True

    # Ctrl shortcuts (P, N handled in text handler)
    # PageUp/PageDown -> scroll transcript by most of a screen
    page = max(1, state.transcript_view_height - 2) if state.transcript_view_height else 8
    if event.name == "pageup" and _scroll_transcript_by(args, state, page):
        rerender()
        return True

    if event.name == "pagedown" and _scroll_transcript_by(args, state, -page):
        rerender()
        return True

    # Up/Down arrows (history or command selection)
    if event.name == "up":
        _handle_up_arrow(args, state, visible_commands, rerender)
        return True

    if event.name == "down":
        _handle_down_arrow(args, state, visible_commands, rerender)
        return True

    return False


def _remove_pending_image(state: ScreenState, rerender: Callable[[], None]) -> None:
    if state.pending_images:
        state.pending_images.pop()
        state.status = f"Image removed ({len(state.pending_images)} remaining)"
    rerender()


def _handle_normal_mode_return(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
    input_mode: InputMode = "steer",
) -> None:
    """Handle Return key in normal mode."""
    from pepsicode.tui import app

    if state.is_busy and state.input.strip().partition(" ")[0] not in {"/agents", "/answer", "/panel"}:
        # Admission can race with worker settlement. A closed queue keeps the
        # draft; it must never accidentally start a second run here.
        _enqueue_tty_input(args, state, state.input, input_mode)
        rerender()
        return
    if visible_commands and 0 <= state.selected_slash_index < len(visible_commands):
        selected = visible_commands[state.selected_slash_index]
        usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
        # If input already matches the command exactly, submit instead of completing
        picker_commands = {
            "/model",
            "/effort",
            "/provider",
            "/permissions",
            "/permissions default",
            "/tree",
            "/fork",
            "/resume",
            "/hooks",
            "/worktree",
            "/worktree enter",
            "/worktree exit",
        }
        if state.input.strip() == usage or usage in picker_commands:
            state.selected_slash_index = 0
            submitted = usage if usage in picker_commands else state.input
            state.input = ""
            state.cursor_offset = 0
            state.composer_scroll_row = 0
            rerender()
            if app._handle_input(args, state, rerender, submitted):
                raise SystemExit(0)
            rerender()
            return
        # Otherwise, complete the command in the input field
        state.input = usage
        state.cursor_offset = len(state.input)
        state.composer_scroll_row = 0
        state.selected_slash_index = 0
        rerender()
        return

    submitted = state.input
    state.input = ""
    state.cursor_offset = 0
    state.composer_scroll_row = 0
    state.selected_slash_index = 0
    rerender()
    if app._handle_input(args, state, rerender, submitted):
        raise SystemExit(0)
    rerender()


def _handle_normal_mode_tab(
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Tab key for slash command autocompletion."""
    selected = visible_commands[min(state.selected_slash_index, len(visible_commands) - 1)]
    usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
    state.input = usage + " "
    state.cursor_offset = len(state.input)
    state.selected_slash_index = 0
    rerender()


def _handle_normal_mode_navigation(
    state: ScreenState,
    event: KeyEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle navigation and editing keys. Returns True if handled."""
    if event.name == "backspace" and state.cursor_offset == 0 and state.pending_images:
        _remove_pending_image(state, rerender)
        return True
    if event.name == "backspace" and state.cursor_offset > 0:
        state.input = state.input[: state.cursor_offset - 1] + state.input[state.cursor_offset :]
        state.cursor_offset -= 1
        state.selected_slash_index = 0
        rerender()
        return True

    if event.name == "delete" and state.cursor_offset < len(state.input):
        state.input = state.input[: state.cursor_offset] + state.input[state.cursor_offset + 1 :]
        state.selected_slash_index = 0
        rerender()
        return True

    if event.name == "home":
        state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "home")
        rerender()
        return True

    if event.name == "end":
        state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "end")
        rerender()
        return True

    if event.name == "left":
        state.cursor_offset = max(0, state.cursor_offset - 1)
        rerender()
        return True

    if event.name == "right":
        state.cursor_offset = min(len(state.input), state.cursor_offset + 1)
        rerender()
        return True

    if event.name == "escape":
        state.input = ""
        state.pending_images.clear()
        state.cursor_offset = 0
        state.composer_scroll_row = 0
        state.selected_slash_index = 0
        rerender()
        return True

    return False


def _handle_up_arrow(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Up arrow key."""
    from pepsicode.tui import app

    if visible_commands:
        state.selected_slash_index = (state.selected_slash_index - 1 + len(visible_commands)) % len(visible_commands)
        rerender()
        return
    if state.input:
        prompt_width = state.composer_prompt_width or max(4, app._get_terminal_size()[0] - 8)
        moved = move_cursor_vertical(state.input, state.cursor_offset, prompt_width, -1)
        if moved is not None:
            state.cursor_offset = moved
            rerender()
            return
    if _history_up(state):
        rerender()


def _handle_down_arrow(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
) -> None:
    """Handle Down arrow key."""
    from pepsicode.tui import app

    if visible_commands:
        state.selected_slash_index = (state.selected_slash_index + 1) % len(visible_commands)
        rerender()
        return
    if state.input:
        prompt_width = state.composer_prompt_width or max(4, app._get_terminal_size()[0] - 8)
        moved = move_cursor_vertical(state.input, state.cursor_offset, prompt_width, 1)
        if moved is not None:
            state.cursor_offset = moved
            rerender()
            return
    if _history_down(state):
        rerender()


def _handle_normal_mode_text(
    args: TtyAppArgs,
    state: ScreenState,
    event: TextEvent,
    visible_commands: list,
    rerender: Callable[[], None],
) -> bool:
    """Handle text events in normal mode. Returns True if handled."""
    if event.meta and event.text.lower() == "v":
        _paste_clipboard_image(state, rerender)
        return True
    # Digit quick-select for slash commands (1-9)
    if visible_commands and event.text.isdigit() and not event.ctrl:
        idx = int(event.text) - 1
        if 0 <= idx < len(visible_commands):
            selected = visible_commands[idx]
            usage = getattr(selected, "completion_text", getattr(selected, "usage", str(selected)))
            state.input = usage
            state.cursor_offset = len(state.input)
            state.composer_scroll_row = 0
            state.selected_slash_index = 0
            rerender()
            return True

    # Ctrl shortcuts
    if event.ctrl:
        if event.text == "u":  # Ctrl-U -> clear line
            state.input = ""
            state.cursor_offset = 0
            state.composer_scroll_row = 0
            state.selected_slash_index = 0
            rerender()
            return True

        if event.text == "a":  # Ctrl-A -> home / jump to top
            if not state.input:
                if _jump_transcript_to_edge(args, state, "top"):
                    rerender()
                return True
            state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "home")
            rerender()
            return True

        if event.text == "e":  # Ctrl-E -> end / jump to bottom
            if not state.input:
                if _jump_transcript_to_edge(args, state, "bottom"):
                    rerender()
                return True
            state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "end")
            rerender()
            return True

        if event.text == "p":  # Ctrl-P -> history up
            if _history_up(state):
                rerender()
            return True

        if event.text == "n":  # Ctrl-N -> history down
            if _history_down(state):
                rerender()
            return True

        if event.text == "o":  # Ctrl-O -> fold/unfold latest activity
            if _toggle_latest_activity_group(state):
                rerender()
            return True

        return False

    # Regular text input (accept any non-empty text, including multi-byte CJK/emoji)
    if not event.ctrl and event.text:
        state.input = state.input[: state.cursor_offset] + event.text + state.input[state.cursor_offset :]
        state.cursor_offset += len(event.text)
        state.selected_slash_index = 0
        state.history_index = len(state.history)
        rerender()
        return True

    return False


def _handle_normal_mode_wheel(
    args: TtyAppArgs,
    state: ScreenState,
    event: WheelEvent,
    rerender: Callable[[], None],
) -> bool:
    """Handle wheel events in normal mode for scrolling. Returns True if handled."""
    delta = 3 if event.direction == "up" else -3
    if _scroll_transcript_by(args, state, delta):
        if state.selection_dragging and state.transcript_selection is not None and state.selection_drag_pos is not None:
            _sync_transcript_selection_after_scroll(state, *state.selection_drag_pos)
        rerender()
        return True
    return False


def _is_ctrl_c(event: ParsedInputEvent) -> bool:
    if not isinstance(event, (KeyEvent, TextEvent)):
        return False
    if isinstance(event, KeyEvent) and event.shift:
        return False
    return event.ctrl and (
        (isinstance(event, KeyEvent) and event.name == "c")
        or (isinstance(event, TextEvent) and event.text.lower() == "c")
    )


def _is_copy_shortcut(event: ParsedInputEvent) -> bool:
    """Return True for Ctrl+C, Ctrl+Shift+C, Ctrl+Insert, or Alt/Meta+C."""
    if _is_ctrl_c(event):
        return True
    if isinstance(event, KeyEvent):
        return event.ctrl and event.name in {"c", "insert"}
    if isinstance(event, TextEvent):
        return event.meta and not event.ctrl and event.text.lower() == "c"
    return False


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
    from pepsicode.tui import app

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
    from pepsicode.tui import app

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
                    state.selection_autoscroll_at = app.time.monotonic()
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
                    group_id = state.activity_header_rows.get(event.y)
                    if group_id is not None:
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
                        elif action and action[0] == "detail" and state.session:
                            view = session_trace_view(state.session, trace_id=action[1])
                            _push_transcript_entry(state, kind="assistant", body=format_trace_view(view))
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


def _handle_feedback_mode_event(
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    """Handle events when in feedback mode (rejection guidance input)."""
    pending = state.pending_approval
    if not pending:
        return

    if isinstance(event, KeyEvent):
        if event.name == "escape":
            pending.feedback_mode = False
            pending.feedback_input = ""
            rerender()
            return
        if event.name == "return":
            approval_result.clear()
            approval_result["decision"] = "deny_with_feedback"
            approval_result["feedback"] = pending.feedback_input
            approval_event.set()
            rerender()
            return
        if event.name == "backspace":
            if pending.feedback_input:
                pending.feedback_input = pending.feedback_input[:-1]
                rerender()
            return

    if isinstance(event, TextEvent) and not event.ctrl:
        pending.feedback_input += event.text
        rerender()
