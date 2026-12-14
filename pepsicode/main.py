from __future__ import annotations

import os
import sys
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pepsicode.permissions import PermissionManager
    from pepsicode.tui.types import TranscriptEntry
    from pepsicode.types import ChatMessage

# Defer session, tool, hook, and TUI imports until a command needs them while
# preserving compatibility attributes for callers and test monkeypatches.
_EXPORTS: dict[str, str] = {
    "TraceManager": "pepsicode.agents.trace",
    "expand_prompt_command": "pepsicode.cli.cli_commands",
    "try_handle_local_command": "pepsicode.cli.cli_commands",
    "_print_hook_notifications": "pepsicode.cli.entrypoint",
    "_render_banner": "pepsicode.cli.entrypoint",
    "_render_quick_start": "pepsicode.cli.entrypoint",
    "parse_args": "pepsicode.cli.entrypoint",
    "report_config_failure": "pepsicode.cli.entrypoint",
    "restore_worktree_hint": "pepsicode.cli.entrypoint",
    "shutdown_runtime": "pepsicode.cli.entrypoint",
    "parse_local_tool_shortcut": "pepsicode.cli.local_tool_shortcuts",
    "maybe_handle_management_command": "pepsicode.cli.manage_cli",
    "_append_transcript": "pepsicode.cli.pipe_runner",
    "_make_cli_permission_prompt": "pepsicode.cli.pipe_runner",
    "_save_transcript_file": "pepsicode.cli.pipe_runner",
    "run_pipe": "pepsicode.cli.pipe_runner",
    "load_runtime_config": "pepsicode.config",
    "load_history_entries": "pepsicode.context.history",
    "save_history_entries": "pepsicode.context.history",
    "PROMPT_FORMAT_VERSION": "pepsicode.context.prompt",
    "build_session_prompt": "pepsicode.context.prompt",
    "run_agent_turn": "pepsicode.core.agent_loop",
    "create_new_session": "pepsicode.core.session",
    "get_latest_session": "pepsicode.core.session",
    "load_session": "pepsicode.core.session",
    "same_workspace": "pepsicode.core.session",
    "save_session": "pepsicode.core.session",
    "checkout_entry": "pepsicode.core.session_tree",
    "copy_session": "pepsicode.core.session_tree",
    "format_tree": "pepsicode.core.session_tree",
    "prepare_regeneration": "pepsicode.core.session_tree",
    "record_messages": "pepsicode.core.session_tree",
    "recording_session": "pepsicode.core.session_tree",
    "run_verified_turn": "pepsicode.core.verification",
    "HookContext": "pepsicode.hooks",
    "HookEvent": "pepsicode.hooks",
    "create_hook_engine": "pepsicode.hooks",
    "AnthropicModelAdapter": "pepsicode.llm.anthropic_adapter",
    "MockModelAdapter": "pepsicode.llm.mock_model",
    "refresh_model_catalog": "pepsicode.llm.model_discovery",
    "model_settings_snapshot": "pepsicode.llm.providers",
    "PermissionManager": "pepsicode.permissions",
    "RuntimeFactories": "pepsicode.runtime_bootstrap",
    "assemble_runtime": "pepsicode.runtime_bootstrap",
    "ToolContext": "pepsicode.tooling",
    "create_default_tool_registry": "pepsicode.tools",
    "run_tty_app": "pepsicode.tui.app",
    "format_transcript_text": "pepsicode.tui.transcript",
    "TranscriptEntry": "pepsicode.tui.types",
    "ChatMessage": "pepsicode.types",
    "resolve_tool_path": "pepsicode.workspace",
}


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def _attr(name: str) -> Any:
    if name in globals():
        return globals()[name]
    return __getattr__(name)


# 当地命令处理器：处理以 "/" 开头的命令，如 "/tools" 列出可用工具，或其他自定义命令
def _handle_local_command(
    user_input: str,
    tools: Any,
    permissions: Any = None,
    hook_engine: Any = None,
    *,
    runtime: Any = None,
    model_adapter: Any = None,
    messages: Any = None,
    context_manager: Any = None,
    cwd: Any = None,
) -> str | None:
    if user_input == "/tools":
        return "\n".join(f"{tool.name}: {tool.description}" for tool in tools.list())
    if user_input == "/hooks" or user_input.startswith("/hooks "):
        return hook_engine.handle_command(user_input) if hook_engine is not None else "Hooks are unavailable."
    local_result: str | None = _attr("try_handle_local_command")(
        user_input,
        tools=tools,
        permissions=permissions,
        runtime=runtime,
        model_adapter=model_adapter,
        messages=messages,
        context_manager=context_manager,
        cwd=cwd or getattr(permissions, "cwd", None),
    )
    return local_result


def _prepare_tty_startup_permissions(permissions: PermissionManager, cwd: str, resume_session: str | None) -> None:
    """Set the effective mode before startup hooks and the welcome banner run."""
    if resume_session:
        session = (
            _attr("get_latest_session")(workspace=str(Path(cwd).resolve()))
            if resume_session == "latest"
            else _attr("load_session")(resume_session)
        )
        if session is not None and _attr("same_workspace")(cwd, session.workspace):
            permissions.set_access_mode(session.access_mode)
            permissions.restore_plan_state(session.permission_mode, session.plan_file_path)
            return
    permissions.enter_plan_mode()


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "service":
        from pepsicode.service.cli import main as service_main

        raise SystemExit(service_main(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "acp":
        from pepsicode.acp.__main__ import main as acp_main

        raise SystemExit(acp_main(sys.argv[2:]))

    args = _attr("parse_args")()

    if getattr(args, "acp", False):
        from pepsicode.acp import run_acp_stdio

        raise SystemExit(run_acp_stdio(log_level=args.log_level))

    # Initialize logging
    from pepsicode.logging_config import get_logger, setup_logging

    # The interactive renderer owns the terminal; diagnostics remain in pepsicode.log.
    setup_logging(level=args.log_level, log_to_console=not sys.stdin.isatty())

    if args.validate_config:
        from pepsicode.config import format_config_diagnostic

        print(format_config_diagnostic())
        return

    if args.install:
        from pepsicode.cli.install import main as install_main

        install_main()
        return

    cwd = str(Path.cwd())
    argv = sys.argv[1:]

    if _attr("maybe_handle_management_command")(cwd, [arg for arg in argv if not arg.startswith("--")]):
        return

    def prepare_permissions(permissions: PermissionManager) -> None:
        if sys.stdin.isatty() and not args.list_sessions:
            _prepare_tty_startup_permissions(permissions, cwd, args.resume)

    services = _attr("assemble_runtime")(
        cwd,
        factories=_attr("RuntimeFactories")(
            load_config=_attr("load_runtime_config"),
            refresh_catalog=_attr("refresh_model_catalog"),
            make_trace_manager=_attr("TraceManager"),
            make_tools=_attr("create_default_tool_registry"),
            make_permissions=_attr("PermissionManager"),
            make_hooks=_attr("create_hook_engine"),
            make_mock_model=_attr("MockModelAdapter"),
            make_model=_attr("AnthropicModelAdapter"),
        ),
        prompt=_attr("_make_cli_permission_prompt")() if sys.stdin.isatty() else None,
        prepare_permissions=prepare_permissions,
        config_failed=_attr("report_config_failure"),
    )
    runtime = services.runtime
    tools = services.tools
    permissions = services.permissions
    hook_engine = services.hook_engine
    memory_mgr = services.memory_manager
    logger = get_logger("main")
    if runtime:
        logger.info("Context manager initialized for model: %s", runtime.get("model", "unknown"))
    logger.info("Memory manager initialized")
    worktree_session_hint = _attr("restore_worktree_hint")(cwd)

    messages: list[ChatMessage] = [
        {
            "role": "system",
            "_prompt_format": _attr("PROMPT_FORMAT_VERSION"),
            "content": _attr("build_session_prompt")(
                cwd,
                permissions.get_summary(),
                skills=tools.get_skills(),
                mcp_servers=tools.get_mcp_servers(),
                memory_manager=memory_mgr,
                governance=bool(runtime.get("governance")) if runtime else False,
                plan_mode=permissions.is_plan_mode,
                plan_file_path=permissions.plan_file_path,
                dynamic_sections=[],
            ),
        }
    ]
    history = _attr("load_history_entries")()
    transcript: list[TranscriptEntry] = []

    print(
        _attr("_render_banner")(
            runtime,
            cwd,
            permissions.get_summary(),
            {
                "transcriptCount": 0,
                "messageCount": len(messages),
                "skillCount": len(tools.get_skills()),
                "mcpCount": len(tools.get_mcp_servers()),
            },
        )
    )
    if worktree_session_hint:
        print(worktree_session_hint)
    _attr("_print_hook_notifications")(hook_engine)

    if os.environ.get("PEPSI_CODE_SHOW_GUIDE", "") == "1":
        print(_attr("_render_quick_start")())
    elif sys.stdin.isatty():
        print("")

    try:
        if not sys.stdin.isatty():
            _attr("run_pipe")(
                cwd,
                services,
                messages,
                history,
                transcript,
                handle_local_command=_handle_local_command,
                runner=_attr("run_agent_turn"),
                verified_runner=_attr("run_verified_turn"),
                save_history=_attr("save_history_entries"),
                save_transcript=_attr("_save_transcript_file"),
                append_transcript=_attr("_append_transcript"),
                print_notifications=_attr("_print_hook_notifications"),
            )
            return
        _attr("run_tty_app")(
            runtime=runtime,
            tools=tools,
            model=services.model,
            context_manager=services.context_manager,
            messages=messages,
            cwd=cwd,
            permissions=permissions,
            resume_session=args.resume,
            list_sessions_only=args.list_sessions,
            cost_tracker=services.cost_tracker,
            trace_manager=services.trace_manager,
            hook_engine=hook_engine,
            memory=memory_mgr,
        )
    except KeyboardInterrupt:
        if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
            print("\n\nInterrupted by user. Shutting down gracefully...")
    finally:
        _attr("shutdown_runtime")(cwd, tools, permissions, hook_engine, _attr("_print_hook_notifications"))


if __name__ == "__main__":
    main()
