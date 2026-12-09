from __future__ import annotations

import os
import sys
from pathlib import Path

from pepsicode.agents.trace import TraceManager
from pepsicode.cli.cli_commands import expand_prompt_command as expand_prompt_command
from pepsicode.cli.cli_commands import try_handle_local_command
from pepsicode.cli.entrypoint import (
    _print_hook_notifications,
    _render_banner,
    _render_quick_start,
    parse_args,
    report_config_failure,
    restore_worktree_hint,
    shutdown_runtime,
)
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut as parse_local_tool_shortcut
from pepsicode.cli.manage_cli import maybe_handle_management_command
from pepsicode.cli.pipe_runner import _append_transcript, _make_cli_permission_prompt, _save_transcript_file, run_pipe
from pepsicode.config import load_runtime_config
from pepsicode.context.history import load_history_entries, save_history_entries
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn
from pepsicode.core.session import create_new_session as create_new_session
from pepsicode.core.session import get_latest_session, load_session, same_workspace
from pepsicode.core.session import save_session as save_session
from pepsicode.core.session_tree import (  # noqa: F401 - retained for callers of the original entrypoint
    checkout_entry,
    copy_session,
    format_tree,
    prepare_regeneration,
    record_messages,
    recording_session,
)
from pepsicode.core.verification import run_verified_turn
from pepsicode.hooks import HookContext as HookContext
from pepsicode.hooks import HookEvent as HookEvent
from pepsicode.hooks import create_hook_engine
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.providers import model_settings_snapshot as model_settings_snapshot
from pepsicode.permissions import PermissionManager
from pepsicode.runtime_bootstrap import RuntimeFactories, assemble_runtime
from pepsicode.tooling import ToolContext as ToolContext
from pepsicode.tools import create_default_tool_registry
from pepsicode.tui.app import run_tty_app
from pepsicode.tui.transcript import format_transcript_text as format_transcript_text
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import ChatMessage
from pepsicode.workspace import resolve_tool_path as resolve_tool_path


# 当地命令处理器：处理以 "/" 开头的命令，如 "/tools" 列出可用工具，或其他自定义命令
def _handle_local_command(
    user_input: str,
    tools,
    permissions=None,
    hook_engine=None,
    *,
    runtime=None,
    model_adapter=None,
    messages=None,
    context_manager=None,
    cwd=None,
) -> str | None:
    if user_input == "/tools":
        return "\n".join(f"{tool.name}: {tool.description}" for tool in tools.list())
    if user_input == "/hooks" or user_input.startswith("/hooks "):
        return hook_engine.handle_command(user_input) if hook_engine is not None else "Hooks are unavailable."
    local_result = try_handle_local_command(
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
            get_latest_session(workspace=str(Path(cwd).resolve()))
            if resume_session == "latest"
            else load_session(resume_session)
        )
        if session is not None and same_workspace(cwd, session.workspace):
            permissions.set_access_mode(session.access_mode)
            permissions.restore_plan_state(session.permission_mode, session.plan_file_path)
            return
    permissions.enter_plan_mode()


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "service":
        from pepsicode.service.cli import main as service_main

        raise SystemExit(service_main(sys.argv[2:]))

    args = parse_args()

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

    if maybe_handle_management_command(cwd, [arg for arg in argv if not arg.startswith("--")]):
        return

    def prepare_permissions(permissions: PermissionManager) -> None:
        if sys.stdin.isatty() and not args.list_sessions:
            _prepare_tty_startup_permissions(permissions, cwd, args.resume)

    services = assemble_runtime(
        cwd,
        factories=RuntimeFactories(
            load_config=load_runtime_config,
            refresh_catalog=refresh_model_catalog,
            make_trace_manager=TraceManager,
            make_tools=create_default_tool_registry,
            make_permissions=PermissionManager,
            make_hooks=create_hook_engine,
            make_mock_model=MockModelAdapter,
            make_model=AnthropicModelAdapter,
        ),
        prompt=_make_cli_permission_prompt() if sys.stdin.isatty() else None,
        prepare_permissions=prepare_permissions,
        config_failed=report_config_failure,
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
    worktree_session_hint = restore_worktree_hint(cwd)

    messages: list[ChatMessage] = [
        {
            "role": "system",
            "_prompt_format": PROMPT_FORMAT_VERSION,
            "content": build_session_prompt(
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
    history = load_history_entries()
    transcript: list[TranscriptEntry] = []

    print(
        _render_banner(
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
    _print_hook_notifications(hook_engine)

    if os.environ.get("PEPSI_CODE_SHOW_GUIDE", "") == "1":
        print(_render_quick_start())
    elif sys.stdin.isatty():
        print("")

    try:
        if not sys.stdin.isatty():
            run_pipe(
                cwd,
                services,
                messages,
                history,
                transcript,
                handle_local_command=_handle_local_command,
                runner=run_agent_turn,
                verified_runner=run_verified_turn,
                save_history=save_history_entries,
                save_transcript=_save_transcript_file,
                append_transcript=_append_transcript,
                print_notifications=_print_hook_notifications,
            )
            return
        run_tty_app(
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
        shutdown_runtime(cwd, tools, permissions, hook_engine, _print_hook_notifications)


if __name__ == "__main__":
    main()
