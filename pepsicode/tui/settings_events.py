"""Settings picker and provider setup interactions."""

from __future__ import annotations

from collections.abc import Callable

from pepsicode.cli.model_commands import update_session_model_settings
from pepsicode.context.context_manager import ContextManager
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import apply_model_settings, update_context_window
from pepsicode.llm.provider_setup import probe_provider_setup, save_provider_setup
from pepsicode.llm.providers import provider_runtime
from pepsicode.tui.input_parser import KeyEvent, ParsedInputEvent, TextEvent
from pepsicode.tui.provider_wizard import create_provider_wizard, wizard_event
from pepsicode.tui.settings_picker import create_permissions_picker, create_settings_picker
from pepsicode.tui.state_helpers import ScreenState, TtyAppArgs, _push_transcript_entry, _sync_model_settings_state


def _open_settings_picker(
    args: TtyAppArgs,
    state: ScreenState,
    kind: str,
    *,
    notice: str = "",
    return_input: str = "",
    provider: str | None = None,
) -> None:
    if kind == "permissions":
        state.settings_picker = create_permissions_picker(args.permissions.access_mode.value)
        state.input = ""
        state.cursor_offset = 0
        return
    if kind != "provider" and (not args.runtime or isinstance(args.model, MockModelAdapter)):
        _push_transcript_entry(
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
        _push_transcript_entry(state, kind="assistant", status="error", body=str(error))
        return
    state.input = ""
    state.cursor_offset = 0


def _handle_settings_picker_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from pepsicode.tui import app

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
                            state.autosave.force_save()
                except (ValueError, OSError) as error:
                    picker.error = str(error)
                else:
                    _push_transcript_entry(state, kind="assistant", body=f"权限模式：{option.label} √")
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
                    state.provider_wizard = create_provider_wizard("custom")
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
                    state.provider_wizard = create_provider_wizard(option.value)
                rerender()
                return
            runtime = args.runtime
            if runtime is None:
                return
            model = option.value if picker.kind == "model" else runtime["model"]
            effort = (
                option.value
                if picker.kind == "effort"
                else (
                    runtime.get("reasoningEffort", "default")
                    if model == runtime["model"] and picker.provider == runtime.get("provider")
                    else "default"
                )
            )
            try:
                args.permissions.ensure_local_command_allowed(f"/{picker.kind} {option.value}")
                update_session_model_settings(
                    runtime=runtime,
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
                _push_transcript_entry(state, kind="assistant", body=f"{label}。下一轮生效，{scope}")
                state.input = picker.return_input
                state.cursor_offset = len(state.input)
                state.settings_picker = None
    rerender()


def _handle_provider_wizard_event(
    args: TtyAppArgs, state: ScreenState, event: ParsedInputEvent, rerender: Callable[[], None]
) -> None:
    from pepsicode.tui import app

    wizard = state.provider_wizard
    if wizard is None:
        return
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
                runtime = args.runtime if args.runtime is not None else {"model": ""}
                if wizard.candidate is None:
                    raise ValueError("Probe the provider before saving its configuration.")
                save_provider_setup(runtime, wizard.draft, wizard.candidate)
                args.runtime = runtime
                # Bootstrap first-run mock fallback into a real adapter without dropping history.
                if isinstance(args.model, MockModelAdapter):
                    old_tools = args.tools
                    verification = snapshot_verification_state(old_tools, args.runtime)
                    args.tools = app.create_default_tool_registry(
                        args.cwd, runtime=runtime, cost_tracker=args.cost_tracker, trace_manager=args.trace_manager
                    )
                    args.model = AnthropicModelAdapter(runtime, args.tools)
                    restore_verification_state(args.tools, runtime, verification)
                    old_tools.dispose()
                args.messages[:] = [message for message in args.messages if message.get("role") != "assistant_thinking"]
                if args.context_manager is None:
                    args.context_manager = ContextManager(model=runtime["model"])
                apply_model_settings(runtime, runtime["model"], "default", context_manager=args.context_manager)
                args.context_manager.summarizer = getattr(args.model, "summarize", None)
                _sync_model_settings_state(args, state)
                _push_transcript_entry(
                    state, kind="assistant", body=f"已保存并启用 {runtime['providerName']}，模型：{runtime['model']}。"
                )
                wizard.draft.clear()
                wizard.candidate = None
                wizard.text, wizard.cursor = "", 0
                state.provider_wizard = None
        except (ValueError, OSError, RuntimeError) as error:
            wizard.error = str(error)
    rerender()
