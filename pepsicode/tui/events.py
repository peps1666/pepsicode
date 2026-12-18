"""Dispatch terminal input to the active modal or normal editor."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future
from functools import partial
from typing import Any

from pepsicode.cli.model_commands import update_session_model_settings
from pepsicode.context.context_manager import ContextManager
from pepsicode.core.input_queue import InputMode
from pepsicode.core.session import SessionMetadata, delete_session, list_sessions, load_session
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.hooks import HookEvent
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import apply_model_settings, update_context_window
from pepsicode.llm.provider_setup import probe_provider_setup, save_provider_setup
from pepsicode.llm.providers import provider_runtime
from pepsicode.runtime_bootstrap import RuntimeFactories, swap_provider_runtime
from pepsicode.tui.chrome import get_permission_prompt_max_scroll_offset
from pepsicode.tui.image_input import pasted_image_path
from pepsicode.tui.input import line_edge_offset, move_cursor_vertical
from pepsicode.tui.input_parser import KeyEvent, ParsedInputEvent, PasteEvent, TextEvent, WheelEvent
from pepsicode.tui.provider_wizard import create_provider_wizard, wizard_event
from pepsicode.tui.settings_picker import create_permissions_picker, create_settings_picker

from .commands import _enqueue_tty_input, _get_visible_commands, _paste_clipboard_image, _toggle_sidebar
from .selection import (
    _handle_selection_event,
    _jump_transcript_to_edge,
    _scroll_transcript_by,
    _sync_transcript_selection_after_scroll,
)
from .state import (
    ScreenState,
    TtyAppArgs,
    _complete_input_write,
    _drain_tty_hook_notifications,
    _emit_tty_hook,
    _queue_ui_write,
    _sync_model_settings_state,
)
from .stream_renderer import _toggle_latest_activity_group
from .turn_runner import _restore_returned_inputs


def _open_settings_picker(
    args: TtyAppArgs,
    state: ScreenState,
    kind: str,
    *,
    notice: str = "",
    return_input: str = "",
    provider: str | None = None,
) -> None:
    from . import app

    if kind == "permissions":
        state.settings_picker = create_permissions_picker(args.permissions.access_mode.value)
        state.input = ""
        state.cursor_offset = 0
        return
    if kind != "provider" and (not args.runtime or isinstance(args.model, MockModelAdapter)):
        app._push_transcript_entry(
            state, kind="assistant", status="error", body="Mock 模式下无法选择模型或思考强度，请先配置 API。"
        )
        return
    try:
        candidate = provider_runtime(args.runtime or {"model": "mock"}, provider)
        if kind != "provider":
            refresh_model_catalog(candidate)
            if candidate is args.runtime:
                update_context_window(candidate, args.context_manager)
        state.settings_picker = create_settings_picker(candidate, kind, notice=notice, return_input=return_input)
    except ValueError as error:
        app._push_transcript_entry(state, kind="assistant", status="error", body=str(error))
        return
    state.input = ""
    state.cursor_offset = 0


def _handle_settings_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

    picker = state.settings_picker
    if picker is None:
        return
    if picker.kind == "permissions":
        if isinstance(event, KeyEvent):
            if event.name == "escape":
                state.settings_picker = None
            elif event.name in {"up", "down"}:
                picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
            elif event.name == "return":
                option = picker.options[picker.selected]
                if option.value == "__workspace_default__":
                    state.settings_picker = None
                    app._handle_input(args, state, rerender, "/permissions default")
                    rerender()
                    return
                try:
                    args.permissions.set_access_mode(option.value)
                    if state.session:
                        state.session.access_mode = option.value
                        state.session.permission_mode = args.permissions.mode.value
                        state.session.plan_file_path = args.permissions.plan_file_path
                        if state.autosave:
                            state.autosave.mark_dirty()
                            _queue_ui_write(state, app.save_session, state.session)
                except (ValueError, OSError) as error:
                    picker.error = str(error)
                else:
                    app._push_transcript_entry(state, kind="assistant", body=f"权限模式：{option.label} √")
                    state.settings_picker = None
        rerender()
        return
    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "r":
        candidate = provider_runtime(args.runtime or {"model": "mock"}, picker.provider)
        if picker.kind != "provider":
            refresh_model_catalog(candidate, force=True)
            if candidate is args.runtime:
                update_context_window(candidate, args.context_manager)
        updated = create_settings_picker(candidate, picker.kind, return_input=picker.return_input)
        updated.persist = picker.persist
        state.settings_picker = updated
        rerender()
        return
    if isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "s":
        picker.persist = not picker.persist
    elif isinstance(event, KeyEvent):
        if event.name == "escape":
            state.input = picker.return_input
            state.cursor_offset = len(state.input)
            state.settings_picker = None
        elif event.name in {"up", "down"} and picker.options:
            picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
        elif event.name == "return" and picker.options:
            option = picker.options[picker.selected]
            if picker.kind == "provider":
                if option.value == "__add__":
                    state.settings_picker = None
                    state.provider_wizard = create_provider_wizard("custom", create_new=True)
                    rerender()
                    return
                try:
                    candidate = provider_runtime(args.runtime or {"model": "mock"}, option.value)
                    refresh_model_catalog(candidate)
                    updated = create_settings_picker(candidate, "model", return_input=picker.return_input)
                    updated.persist = picker.persist
                    state.settings_picker = updated
                except ValueError:
                    state.settings_picker = None
                    profiles = (args.runtime or {}).get("_providerRuntimes", {})
                    existing_profile = profiles.get(option.value)
                    state.provider_wizard = create_provider_wizard(
                        option.value,
                        create_new=option.value == "custom" and existing_profile is None,
                        existing_profile=existing_profile,
                    )
                rerender()
                return
            model = option.value if picker.kind == "model" else args.runtime["model"]
            effort = (
                option.value
                if picker.kind == "effort"
                else (
                    args.runtime.get("reasoningEffort", "default")
                    if model == args.runtime["model"] and picker.provider == args.runtime.get("provider")
                    else "default"
                )
            )
            try:
                args.permissions.ensure_local_command_allowed(f"/{picker.kind} {option.value}")
                update_session_model_settings(
                    runtime=args.runtime,
                    model_adapter=args.model,
                    model=model,
                    effort=effort,
                    persist=picker.persist,
                    messages=args.messages,
                    context_manager=args.context_manager,
                    provider=picker.provider,
                )
            except (ValueError, OSError, RuntimeError) as error:
                picker.error = str(error)
            else:
                state.latest_usage = None
                _sync_model_settings_state(args, state)
                label = f"模型：{model}" if picker.kind == "model" else f"思考强度：{option.label}（{option.value}）"
                scope = "已保存为新会话默认设置。" if picker.persist else "仅用于当前会话。"
                app._push_transcript_entry(state, kind="assistant", body=f"{label}。下一轮生效，{scope}")
                state.input = picker.return_input
                state.cursor_offset = len(state.input)
                state.settings_picker = None
    rerender()


def _handle_provider_wizard_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

    wizard = state.provider_wizard
    action = wizard_event(wizard, event)
    if action == "cancel":
        state.provider_wizard = None
    elif action in {"probe", "save"}:
        try:
            args.permissions.ensure_local_command_allowed("/provider add")
            if action == "probe":
                wizard.candidate = probe_provider_setup(wizard.draft)
                wizard.move(5)
            else:
                if state.is_busy:
                    raise ValueError("请等待当前对话结束后再保存")
                swap_provider_runtime(
                    args,
                    wizard.draft,
                    wizard.candidate,
                    factories=RuntimeFactories(
                        make_tools=app.create_default_tool_registry,
                        make_model=AnthropicModelAdapter,
                        make_context=ContextManager,
                    ),
                    mock_model_type=MockModelAdapter,
                    save_setup=save_provider_setup,
                    snapshot_verification=snapshot_verification_state,
                    restore_verification=restore_verification_state,
                    apply_settings=apply_model_settings,
                )
                runtime = args.runtime
                _sync_model_settings_state(args, state)
                app._push_transcript_entry(
                    state, kind="assistant", body=f"已保存并启用 {runtime['providerName']}，模型：{runtime['model']}。"
                )
                wizard.draft.clear()
                wizard.candidate = None
                wizard.text, wizard.cursor = "", 0
                state.provider_wizard = None
        except (ValueError, OSError, RuntimeError) as error:
            wizard.error = str(error)
    rerender()


def _session_rows_for_picker(cwd: str) -> list[SessionMetadata]:
    return list_sessions(workspace=cwd)


def _open_resume_picker(args: TtyAppArgs, state: ScreenState) -> None:
    from . import app

    sessions = _session_rows_for_picker(args.cwd)
    if not sessions:
        state.status = "No saved sessions found."
        app._push_transcript_entry(state, kind="assistant", body="No saved sessions found.")
        return
    state.resume_picker_sessions = sessions
    state.resume_picker_index = 0
    state.input = ""
    state.cursor_offset = 0
    state.status = "Select a session to resume"


def _resume_session_by_id(args: TtyAppArgs, state: ScreenState, session_id: str) -> bool:
    from . import app

    session = load_session(session_id)
    if not session:
        state.status = f"Session '{session_id}' not found."
        app._push_transcript_entry(state, kind="assistant", body=f"Session '{session_id}' not found.")
        return False
    try:
        app._restore_session_into_state(args, state, session)
    except ValueError as error:
        state.status = str(error)
        app._push_transcript_entry(state, kind="assistant", body=str(error))
        return False
    app._push_transcript_entry(
        state,
        kind="assistant",
        body=f"Session {session.session_id[:8]} resumed ({len(session.messages)} messages loaded).",
    )
    _emit_tty_hook(
        args,
        HookEvent.SESSION_RESUME,
        data={"session_id": session.session_id, "message_count": len(session.messages)},
    )
    _drain_tty_hook_notifications(args, state)
    return True


def _scroll_pending_approval_by(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or (not pending.details_expanded and pending.request.get("kind") not in {"command", "plan"}):
        return False
    max_offset = get_permission_prompt_max_scroll_offset(pending.request, expanded=True)
    next_offset = max(0, min(max_offset, pending.details_scroll_offset + delta))
    if next_offset == pending.details_scroll_offset:
        return False
    pending.details_scroll_offset = next_offset
    return True


def _toggle_pending_approval_expand(state: ScreenState) -> bool:
    pending = state.pending_approval
    if not pending or not pending.request.get("details") or pending.request.get("kind") in {"command", "plan"}:
        return False
    pending.details_expanded = not pending.details_expanded
    pending.details_scroll_offset = 0
    return True


def _move_pending_approval_selection(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or pending.feedback_mode:
        return False
    total = len(pending.request.get("choices", []))
    if total <= 0:
        return False
    pending.selected_choice_index = (pending.selected_choice_index + delta + total) % total
    return True


def _history_up(state: ScreenState) -> bool:
    if not state.history or state.history_index <= 0:
        return False
    if state.history_index == len(state.history):
        state.history_draft = state.input
    state.history_index -= 1
    state.input = state.history[state.history_index] if state.history_index < len(state.history) else ""
    state.cursor_offset = len(state.input)
    state.composer_scroll_row = 0
    return True


def _history_down(state: ScreenState) -> bool:
    if state.history_index >= len(state.history):
        return False
    state.history_index += 1
    state.input = (
        state.history_draft
        if state.history_index == len(state.history)
        else (state.history[state.history_index] if state.history_index < len(state.history) else "")
    )
    state.cursor_offset = len(state.input)
    state.composer_scroll_row = 0
    return True


def _handle_command_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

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
    from . import app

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
    app._handle_normal_mode_event(args, state, event, rerender)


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

    # Printable choice keys are handled by the TextEvent handler.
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


def _handle_normal_mode_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
) -> None:
    """Handle input events in normal mode (no pending approval)."""
    from . import app

    if state.provider_wizard is not None:
        _handle_provider_wizard_event(args, state, event, rerender)
        return
    if state.command_picker is not None:
        _handle_command_picker_event(args, state, event, rerender)
        return
    if state.settings_picker is not None:
        app._handle_settings_picker_event(args, state, event, rerender)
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
    from . import app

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
        app._handle_normal_mode_return(
            args, state, visible_commands, rerender, input_mode="follow_up" if event.meta else "steer"
        )
        return True

    if event.name == "up" and event.meta and state.pending_inputs:
        item_id = state.pending_inputs[-1]["id"]

        def complete(result: Future) -> None:
            try:
                result.result()
            except (ValueError, OSError) as error:
                state.status = str(error)
            _restore_returned_inputs(state)

        _complete_input_write(state, partial(state.input_queue.remove, item_id), complete)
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
    from . import app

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
    from . import app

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
    from . import app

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
    if (
        state.agent_panel_start_col is not None
        and event.x is not None
        and event.x >= state.agent_panel_start_col
        and event.y is not None
        and state.transcript_top_row <= event.y < state.transcript_top_row + state.transcript_view_height
    ):
        if state.agent_panel_selected_id:
            footer = state.transcript_top_row + state.transcript_view_height - (2 if delta > 0 else 1)
            action = state.agent_panel_actions.get(footer)
            if action and action[0] == "scroll":
                state.agent_panel_detail_scroll += action[1]
        elif delta < 0:
            next_page = next((value for kind, value in state.agent_panel_actions.values() if kind == "page"), 0)
            if next_page:
                state.agent_panel_offset = next_page
        else:
            visible = len({value for kind, value in state.agent_panel_actions.values() if kind == "detail"})
            state.agent_panel_offset = max(0, state.agent_panel_offset - max(1, visible))
        rerender()
        return True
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
