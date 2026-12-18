from __future__ import annotations

import sys
import threading
from collections.abc import Callable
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
from pepsicode.tui.settings_picker import EFFORT_LABELS, create_permissions_picker, create_settings_picker

from .commands import (
    _cancel_pending_interrupt_send,
    _enqueue_tty_input,
    _get_visible_commands,
    _paste_clipboard_image,
    _remove_queued_input,
    _stop_and_send_now,
    _toggle_sidebar,
)
from .selection import (
    _handle_selection_event,
    _jump_transcript_to_edge,
    _scroll_transcript_by,
    _sync_transcript_selection_after_scroll,
)
from .state import (
    ScreenState,
    TtyAppArgs,
    _drain_tty_hook_notifications,
    _emit_tty_hook,
    _queue_ui_write,
    _sync_model_settings_state,
    _sync_session_permissions,
)
from .stream_renderer import _toggle_latest_activity_group

_PICKER_COMMANDS = frozenset(
    {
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
)
_NAV_DELTAS = {"up": -1, "down": 1, "pageup": -8, "pagedown": 8}


def _set_input(state: ScreenState, text: str = "", *, reset_slash: bool = False) -> None:
    state.input, state.cursor_offset, state.composer_scroll_row = text, len(text), 0
    if reset_slash:
        state.selected_slash_index = 0


def _insert_input(state: ScreenState, text: str, *, reset_history: bool = True) -> None:
    state.input = state.input[: state.cursor_offset] + text + state.input[state.cursor_offset :]
    state.cursor_offset += len(text)
    if reset_history:
        state.selected_slash_index, state.history_index = 0, len(state.history)


def _resolve_approval(
    approval_result: dict[str, Any],
    approval_event: threading.Event,
    rerender: Callable[[], None],
    decision: str,
    **extra: Any,
) -> None:
    approval_result.clear()
    approval_result["decision"] = decision
    approval_result.update(extra)
    approval_event.set()
    rerender()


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
        _set_input(state)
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
    _set_input(state)


def _handle_settings_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

    if (picker := state.settings_picker) is None:
        return
    if picker.kind == "permissions":
        if isinstance(event, KeyEvent):
            if event.name == "escape":
                state.settings_picker = None
            elif event.name in {"up", "down"}:
                picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
            elif event.name == "return":
                opt = picker.options[picker.selected]
                if opt.value == "__workspace_default__":
                    state.settings_picker = None
                    app._handle_input(args, state, rerender, "/permissions default")
                else:
                    try:
                        args.permissions.set_access_mode(opt.value)
                        _sync_session_permissions(args, state, mark_dirty=True)
                        if state.session and state.autosave:
                            _queue_ui_write(state, app.save_session, state.session)
                    except (ValueError, OSError) as error:
                        picker.error = str(error)
                    else:
                        app._push_transcript_entry(state, kind="assistant", body=f"权限模式：{opt.label} √")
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
        updated.persist, state.settings_picker = picker.persist, updated
    elif isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "s":
        picker.persist = not picker.persist
    elif isinstance(event, KeyEvent):
        if event.name == "escape":
            _set_input(state, picker.return_input)
            state.settings_picker = None
        elif event.name in {"up", "down"} and picker.options:
            picker.selected = (picker.selected + (-1 if event.name == "up" else 1)) % len(picker.options)
        elif event.name in {"left", "right"} and picker.kind in {"model", "effort"} and picker.options:
            picker.step_effort(-1 if event.name == "left" else 1)
        elif event.name == "return" and picker.options:
            opt = picker.options[picker.selected]
            if picker.kind == "provider":
                if opt.value == "__add__":
                    state.settings_picker, state.provider_wizard = (
                        None,
                        create_provider_wizard("custom", create_new=True),
                    )
                else:
                    try:
                        candidate = provider_runtime(args.runtime or {"model": "mock"}, opt.value)
                        refresh_model_catalog(candidate)
                        updated = create_settings_picker(candidate, "model", return_input=picker.return_input)
                        updated.persist, state.settings_picker = picker.persist, updated
                    except ValueError:
                        existing_profile = (args.runtime or {}).get("_providerRuntimes", {}).get(opt.value)
                        state.settings_picker, state.provider_wizard = (
                            None,
                            create_provider_wizard(
                                opt.value,
                                create_new=opt.value == "custom" and existing_profile is None,
                                existing_profile=existing_profile,
                            ),
                        )
            else:
                model = opt.value if picker.kind == "model" else args.runtime["model"]
                effort = picker.selected_effort()
                try:
                    args.permissions.ensure_local_command_allowed(f"/{picker.kind} {opt.value}")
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
                    if picker.kind == "model":
                        if len(picker.selected_reasoning_levels()) > 1:
                            eff_label = EFFORT_LABELS.get(effort, (effort, ""))[0]
                            label = f"模型：{model} · 思考强度：{eff_label}（{effort}）"
                        else:
                            label = f"模型：{model}"
                    else:
                        label = f"思考强度：{opt.label}（{opt.value}）"
                    scope = "已保存为新会话默认设置。" if picker.persist else "仅用于当前会话。"
                    app._push_transcript_entry(state, kind="assistant", body=f"{label}。下一轮生效，{scope}")
                    _set_input(state, picker.return_input)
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
                _sync_model_settings_state(args, state)
                app._push_transcript_entry(
                    state,
                    kind="assistant",
                    body=f"已保存并启用 {args.runtime['providerName']}，模型：{args.runtime['model']}。",
                )
                wizard.draft.clear()
                wizard.candidate, wizard.text, wizard.cursor, state.provider_wizard = None, "", 0, None
        except (ValueError, OSError, RuntimeError) as error:
            wizard.error = str(error)
    rerender()


def _session_rows_for_picker(cwd: str) -> list[SessionMetadata]:
    return list_sessions(workspace=cwd)


def _open_resume_picker(args: TtyAppArgs, state: ScreenState) -> None:
    from . import app

    if not (sessions := _session_rows_for_picker(args.cwd)):
        state.status = "No saved sessions found."
        app._push_transcript_entry(state, kind="assistant", body="No saved sessions found.")
        return
    state.resume_picker_sessions, state.resume_picker_index = sessions, 0
    _set_input(state)
    state.status = "Select a session to resume"


def _resume_session_by_id(args: TtyAppArgs, state: ScreenState, session_id: str) -> bool:
    from . import app

    if not (session := load_session(session_id)):
        state.status = msg = f"Session '{session_id}' not found."
        app._push_transcript_entry(state, kind="assistant", body=msg)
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
        args, HookEvent.SESSION_RESUME, data={"session_id": session.session_id, "message_count": len(session.messages)}
    )
    _drain_tty_hook_notifications(args, state)
    return True


def _scroll_pending_approval_by(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or (not pending.details_expanded and pending.request.get("kind") not in {"command", "plan"}):
        return False
    next_off = max(
        0,
        min(
            get_permission_prompt_max_scroll_offset(pending.request, expanded=True),
            pending.details_scroll_offset + delta,
        ),
    )
    if next_off == pending.details_scroll_offset:
        return False
    pending.details_scroll_offset = next_off
    return True


def _toggle_pending_approval_expand(state: ScreenState) -> bool:
    pending = state.pending_approval
    if not pending or not pending.request.get("details") or pending.request.get("kind") in {"command", "plan"}:
        return False
    pending.details_expanded, pending.details_scroll_offset = not pending.details_expanded, 0
    return True


def _step_history(state: ScreenState, delta: int) -> bool:
    if delta < 0:
        if not state.history or state.history_index <= 0:
            return False
        if state.history_index == len(state.history):
            state.history_draft = state.input
        state.history_index -= 1
    else:
        if state.history_index >= len(state.history):
            return False
        state.history_index += 1
    _set_input(
        state,
        state.history_draft
        if state.history_index == len(state.history)
        else (state.history[state.history_index] if state.history_index < len(state.history) else ""),
    )
    return True


def _picker_delta(event: ParsedInputEvent) -> int | None:
    if isinstance(event, WheelEvent):
        return -1 if event.direction == "up" else 1
    return _NAV_DELTAS.get(event.name) if isinstance(event, KeyEvent) else None


def _handle_command_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

    if (picker := state.command_picker) is None:
        return
    if (delta := _picker_delta(event)) is not None:
        if picker.options:
            picker.selected = max(0, min(len(picker.options) - 1, picker.selected + delta))
    elif isinstance(event, KeyEvent) and event.name == "escape":
        state.command_picker = None
    elif isinstance(event, KeyEvent) and event.name == "return" and picker.options:
        opt = picker.options[picker.selected]
        state.command_picker = None
        if opt.draft:
            _set_input(state, opt.value)
        else:
            app._handle_input(args, state, rerender, opt.value)
    else:
        return
    rerender()


def _handle_event(
    args: TtyAppArgs,
    state: ScreenState,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    from . import app

    is_interrupt = _is_ctrl_c(event)
    if not is_interrupt:
        state.exit_requested_at = None
    if _handle_selection_event(state, event, rerender, args=args):
        state.exit_requested_at = None
        return
    if is_interrupt:
        if state.is_busy:
            if state.cancellation_event.is_set() and state.pending_interrupt_send:
                _cancel_pending_interrupt_send(state, rerender)
                return
            state.cancellation_event.set()
            state.exit_requested_at, state.status = None, "Stopping current task..."
        else:
            now = app.time.monotonic()
            if state.exit_requested_at is not None and now - state.exit_requested_at <= 2:
                raise SystemExit(0)
            state.exit_requested_at = now
        rerender()
        return
    if isinstance(event, PasteEvent):
        raw_text = event.text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        text = "".join(ch for ch in raw_text if ch >= " " or ch in "\n\t")
        if state.pending_approval is not None:
            if state.pending_approval.feedback_mode:
                state.pending_approval.feedback_input += text.replace("\n", " ")
        elif state.provider_wizard is not None:
            _handle_provider_wizard_event(args, state, TextEvent(text.strip(), False, False), rerender)
        elif state.settings_picker is None and state.command_picker is None and state.resume_picker_sessions is None:
            if not text and sys.platform == "win32":
                _paste_clipboard_image(state, rerender)
                return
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
                _insert_input(state, text, reset_history=False)
        rerender()
        return
    if (pending := state.pending_approval) is not None:
        _handle_pending_approval_event(state, pending, event, rerender, approval_event, approval_result)
    elif state.resume_picker_sessions is not None:
        _handle_resume_picker_event(args, state, event, rerender)
    else:
        app._handle_normal_mode_event(args, state, event, rerender)


def _handle_resume_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    if not (sessions := state.resume_picker_sessions or []):
        state.resume_picker_sessions, state.resume_picker_index, state.status = None, 0, None
        rerender()
        return
    if (delta := _picker_delta(event)) is not None:
        state.resume_picker_index = max(0, min(len(sessions) - 1, state.resume_picker_index + delta))
    elif isinstance(event, KeyEvent) and event.name == "escape":
        state.resume_picker_sessions, state.resume_picker_index, state.status = None, 0, "Resume cancelled"
    elif isinstance(event, KeyEvent) and event.name == "return":
        _resume_session_by_id(args, state, sessions[state.resume_picker_index].session_id)
    elif isinstance(event, TextEvent) and not event.ctrl and event.text.lower() == "d":
        selected = sessions[state.resume_picker_index]
        if delete_session(selected.session_id):
            if not (remaining := _session_rows_for_picker(args.cwd)):
                state.resume_picker_sessions, state.resume_picker_index = None, 0
                state.status = "Deleted session; no saved sessions remain."
            else:
                state.resume_picker_sessions = remaining
                state.resume_picker_index = min(state.resume_picker_index, len(remaining) - 1)
                state.status = f"Deleted session {selected.session_id[:8]}"
        else:
            state.status = f"Could not delete session {selected.session_id[:8]}"
    else:
        return
    rerender()


def _select_pending_choice(
    state: ScreenState,
    choice: dict,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    if (pending := state.pending_approval) is None:
        return
    if (decision := choice.get("decision", "allow_once")) == "deny_with_feedback":
        pending.feedback_mode, pending.feedback_input = True, ""
        rerender()
        return
    _resolve_approval(approval_result, approval_event, rerender, decision)


def _handle_pending_approval_event(
    state: ScreenState,
    pending: Any,
    event: ParsedInputEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> None:
    if pending.feedback_mode:
        if isinstance(event, KeyEvent):
            if event.name == "escape":
                pending.feedback_mode, pending.feedback_input = False, ""
                rerender()
            elif event.name == "return":
                _resolve_approval(
                    approval_result, approval_event, rerender, "deny_with_feedback", feedback=pending.feedback_input
                )
            elif event.name == "backspace" and pending.feedback_input:
                pending.feedback_input = pending.feedback_input[:-1]
                rerender()
        elif isinstance(event, TextEvent) and not event.ctrl:
            pending.feedback_input += event.text
            rerender()
        return
    if isinstance(event, KeyEvent):
        _handle_pending_approval_key(state, event, rerender, approval_event, approval_result)
    elif isinstance(event, TextEvent) and not event.ctrl:
        if event.text == "v" and _toggle_pending_approval_expand(state):
            rerender()
        elif choice := next((c for c in pending.request.get("choices", []) if event.text == c.get("key")), None):
            _select_pending_choice(state, choice, rerender, approval_event, approval_result)
    elif isinstance(event, WheelEvent):
        _handle_pending_approval_wheel(state, event, rerender)


def _handle_pending_approval_key(
    state: ScreenState,
    event: KeyEvent,
    rerender: Callable[[], None],
    approval_event: threading.Event,
    approval_result: dict[str, Any],
) -> bool:
    if event.name == "escape":
        _resolve_approval(approval_result, approval_event, rerender, "deny_once")
        return True
    if event.name == "return":
        pending = state.pending_approval
        choices = pending.request.get("choices", [])
        if choices and 0 <= pending.selected_choice_index < len(choices):
            _select_pending_choice(
                state, choices[pending.selected_choice_index], rerender, approval_event, approval_result
            )
        else:
            _resolve_approval(approval_result, approval_event, rerender, "allow_once")
        return True
    changed = False
    if event.name in ("up", "down") and (pending := state.pending_approval) and not pending.feedback_mode:
        if total := len(pending.request.get("choices", [])):
            pending.selected_choice_index = (
                pending.selected_choice_index + (-1 if event.name == "up" else 1) + total
            ) % total
            changed = True
    elif event.name in ("pageup", "pagedown"):
        changed = _scroll_pending_approval_by(state, -5 if event.name == "pageup" else 5)
    elif event.ctrl and event.name == "o":
        changed = _toggle_pending_approval_expand(state)
    if changed:
        rerender()
    return changed


def _handle_pending_approval_wheel(state: ScreenState, event: WheelEvent, rerender: Callable[[], None]) -> bool:
    if _scroll_pending_approval_by(state, -3 if event.direction == "up" else 3):
        rerender()
        return True
    return False


def _handle_normal_mode_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from . import app

    if state.provider_wizard is not None:
        _handle_provider_wizard_event(args, state, event, rerender)
    elif state.command_picker is not None:
        _handle_command_picker_event(args, state, event, rerender)
    elif state.settings_picker is not None:
        app._handle_settings_picker_event(args, state, event, rerender)
    else:
        visible = _get_visible_commands(state.input, getattr(args, "cwd", None))
        if isinstance(event, KeyEvent):
            _handle_normal_mode_key(args, state, event, visible, rerender)
        elif isinstance(event, TextEvent):
            _handle_normal_mode_text(args, state, event, visible, rerender)
        elif isinstance(event, WheelEvent):
            _handle_normal_mode_wheel(args, state, event, rerender)


def _remove_pending_image(state: ScreenState, rerender: Callable[[], None]) -> None:
    if state.pending_images:
        state.pending_images.pop()
        state.status = f"Image removed ({len(state.pending_images)} remaining)"
    rerender()


def _handle_normal_mode_key(
    args: TtyAppArgs, state: ScreenState, event: KeyEvent, visible_commands: list, rerender: Callable[[], None]
) -> bool:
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
    if (event.name == "return" and (event.shift or event.ctrl or (event.meta and not state.is_busy))) or (
        event.ctrl and event.name == "j"
    ):
        _insert_input(state, "\n")
        rerender()
        return True
    if event.name == "return":
        app._handle_normal_mode_return(
            args, state, visible_commands, rerender, input_mode="follow_up" if event.meta else "steer"
        )
        return True
    if event.ctrl and event.name == "x":
        if state.is_busy or state.pending_inputs:
            _stop_and_send_now(args, state, rerender)
        return True
    if event.name == "up" and event.meta and state.pending_inputs:
        _remove_queued_input(state, state.pending_inputs[-1]["id"], rerender)
        return True
    if event.name == "tab" and visible_commands:
        sel = visible_commands[min(state.selected_slash_index, len(visible_commands) - 1)]
        usage = getattr(sel, "completion_text", getattr(sel, "usage", str(sel)))
        _set_input(state, usage + " ", reset_slash=True)
        rerender()
        return True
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
            _sync_session_permissions(args, state, mark_dirty=True)
        except (OSError, RuntimeError) as error:
            state.status = f"Unable to switch mode: {error}"
        rerender()
        return True
    if _handle_normal_mode_navigation(state, event, rerender):
        return True
    if event.ctrl and event.name == "o":
        if _toggle_latest_activity_group(state):
            rerender()
        return True
    page = max(1, state.transcript_view_height - 2) if state.transcript_view_height else 8
    if event.name in ("pageup", "pagedown") and _scroll_transcript_by(
        args, state, page if event.name == "pageup" else -page
    ):
        rerender()
        return True
    if event.name in ("up", "down"):
        _handle_vertical_arrow(args, state, visible_commands, rerender, -1 if event.name == "up" else 1)
        return True
    return False


def _handle_normal_mode_return(
    args: TtyAppArgs,
    state: ScreenState,
    visible_commands: list,
    rerender: Callable[[], None],
    input_mode: InputMode = "steer",
) -> None:
    from . import app

    if state.is_busy and state.input.strip().partition(" ")[0] not in {"/agents", "/answer", "/panel"}:
        _enqueue_tty_input(args, state, state.input, input_mode)
        rerender()
        return
    submitted = state.input
    if visible_commands and 0 <= state.selected_slash_index < len(visible_commands):
        sel = visible_commands[state.selected_slash_index]
        usage = getattr(sel, "completion_text", getattr(sel, "usage", str(sel)))
        if state.input.strip() != usage and usage not in _PICKER_COMMANDS:
            _set_input(state, usage, reset_slash=True)
            rerender()
            return
        if usage in _PICKER_COMMANDS:
            submitted = usage
    _set_input(state, "", reset_slash=True)
    rerender()
    if app._handle_input(args, state, rerender, submitted):
        raise SystemExit(0)
    rerender()


def _handle_normal_mode_navigation(state: ScreenState, event: KeyEvent, rerender: Callable[[], None]) -> bool:
    if event.name == "backspace" and state.cursor_offset == 0 and state.pending_images:
        _remove_pending_image(state, rerender)
        return True
    if event.name == "backspace" and state.cursor_offset > 0:
        state.input = state.input[: state.cursor_offset - 1] + state.input[state.cursor_offset :]
        state.cursor_offset, state.selected_slash_index = state.cursor_offset - 1, 0
    elif event.name == "delete" and state.cursor_offset < len(state.input):
        state.input = state.input[: state.cursor_offset] + state.input[state.cursor_offset + 1 :]
        state.selected_slash_index = 0
    elif event.name in ("home", "end"):
        state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, event.name)
    elif event.name == "left":
        state.cursor_offset = max(0, state.cursor_offset - 1)
    elif event.name == "right":
        state.cursor_offset = min(len(state.input), state.cursor_offset + 1)
    elif event.name == "escape":
        if not state.input and not state.pending_images and state.pending_interrupt_send:
            _cancel_pending_interrupt_send(state, rerender)
            return True
        state.pending_images.clear()
        _set_input(state, "", reset_slash=True)
    else:
        return False
    rerender()
    return True


def _handle_vertical_arrow(
    args: TtyAppArgs, state: ScreenState, visible_commands: list, rerender: Callable[[], None], delta: int
) -> None:
    from . import app

    if visible_commands:
        state.selected_slash_index = (state.selected_slash_index + delta) % len(visible_commands)
        rerender()
        return
    if state.input:
        prompt_w = state.composer_prompt_width or max(4, app._get_terminal_size()[0] - 8)
        if (moved := move_cursor_vertical(state.input, state.cursor_offset, prompt_w, delta)) is not None:
            state.cursor_offset = moved
            rerender()
            return
    if _step_history(state, delta):
        rerender()


def _handle_up_arrow(
    args: TtyAppArgs, state: ScreenState, visible_commands: list, rerender: Callable[[], None]
) -> None:
    _handle_vertical_arrow(args, state, visible_commands, rerender, -1)


def _handle_normal_mode_text(
    args: TtyAppArgs, state: ScreenState, event: TextEvent, visible_commands: list, rerender: Callable[[], None]
) -> bool:
    if event.meta and event.text.lower() == "v":
        _paste_clipboard_image(state, rerender)
        return True
    if event.meta and not event.ctrl and event.text.lower() == "s":
        if state.is_busy or state.pending_inputs:
            _stop_and_send_now(args, state, rerender)
            return True
    if (
        visible_commands
        and event.text.isdigit()
        and not event.ctrl
        and 0 <= (idx := int(event.text) - 1) < len(visible_commands)
    ):
        sel = visible_commands[idx]
        _set_input(state, getattr(sel, "completion_text", getattr(sel, "usage", str(sel))), reset_slash=True)
        rerender()
        return True
    if event.ctrl:
        ch = event.text
        if ch == "u":
            _set_input(state, "", reset_slash=True)
            rerender()
        elif ch in ("a", "e"):
            if not state.input:
                if _jump_transcript_to_edge(args, state, "top" if ch == "a" else "bottom"):
                    rerender()
            else:
                state.cursor_offset = line_edge_offset(state.input, state.cursor_offset, "home" if ch == "a" else "end")
                rerender()
        elif ch in ("p", "n"):
            if _step_history(state, -1 if ch == "p" else 1):
                rerender()
        elif ch == "o":
            if _toggle_latest_activity_group(state):
                rerender()
        else:
            return False
        return True
    if event.text:
        _insert_input(state, event.text)
        rerender()
        return True
    return False


def _handle_normal_mode_wheel(
    args: TtyAppArgs, state: ScreenState, event: WheelEvent, rerender: Callable[[], None]
) -> bool:
    delta = 3 if event.direction == "up" else -3
    if (
        state.agent_panel_start_col is not None
        and event.x is not None
        and event.x >= state.agent_panel_start_col
        and event.y is not None
        and state.transcript_top_row <= event.y < state.transcript_top_row + state.transcript_view_height
    ):
        if state.agent_panel_selected_id:
            action = state.agent_panel_actions.get(
                state.transcript_top_row + state.transcript_view_height - (2 if delta > 0 else 1)
            )
            if action and action[0] == "scroll":
                state.agent_panel_detail_scroll += action[1]
        elif delta < 0:
            if next_page := next((v for k, v in state.agent_panel_actions.values() if k == "page"), 0):
                state.agent_panel_offset = next_page
        else:
            visible = len({v for k, v in state.agent_panel_actions.values() if k == "detail"})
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
    if not isinstance(event, (KeyEvent, TextEvent)) or (isinstance(event, KeyEvent) and event.shift):
        return False
    return event.ctrl and (
        (isinstance(event, KeyEvent) and event.name == "c")
        or (isinstance(event, TextEvent) and event.text.lower() == "c")
    )


def _is_copy_shortcut(event: ParsedInputEvent) -> bool:
    if _is_ctrl_c(event):
        return True
    if isinstance(event, KeyEvent):
        return event.ctrl and event.name in {"c", "insert"}
    return isinstance(event, TextEvent) and event.meta and not event.ctrl and event.text.lower() == "c"
