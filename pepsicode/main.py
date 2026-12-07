from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import cast

from pepsicode.agents.trace import TraceManager
from pepsicode.cli.cli_commands import expand_prompt_command, try_handle_local_command
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut
from pepsicode.cli.manage_cli import maybe_handle_management_command
from pepsicode.config import load_runtime_config
from pepsicode.context.history import load_history_entries, save_history_entries
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn
from pepsicode.core.session import create_new_session, get_latest_session, load_session, same_workspace, save_session
from pepsicode.core.session_tree import (
    checkout_entry,
    copy_session,
    format_tree,
    prepare_regeneration,
    record_messages,
    recording_session,
)
from pepsicode.core.verification import run_verified_turn
from pepsicode.hooks import HookContext, HookEvent, create_hook_engine
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.providers import model_settings_snapshot
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext
from pepsicode.tools import create_default_tool_registry
from pepsicode.tui.app import run_tty_app
from pepsicode.tui.transcript import format_transcript_text
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import ChatMessage
from pepsicode.workspace import resolve_tool_path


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


def _print_hook_notifications(hook_engine) -> None:
    if hook_engine is None:
        return
    for notification in hook_engine.drain_notifications():
        marker = "ok" if notification.success else "error"
        print(f"[hook:{notification.hook_id} {marker}] {notification.output}")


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


# 渲染欢迎横幅，显示模型、当前工作目录、权限摘要和工具统计信息（如果在详细模式下）
def _render_banner(runtime: dict | None, cwd: str, permission_summary: list[str], counts: dict[str, int]) -> str:
    model = runtime["model"] if runtime else "unconfigured"
    lines = ["pepsicode - terminal coding agent"]
    if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
        lines.append(f"  Model: {model}")
        lines.append(f"  CWD:   {cwd}")
        if permission_summary:
            for perm in permission_summary[:2]:
                lines.append(f"  {perm}")
        lines.append(
            f"  Skills: {counts['skillCount']} | MCP: {counts['mcpCount']} | Transcript: {counts['transcriptCount']}"
        )
    return "\n".join(lines)


# 渲染快速入门指南，提供常用命令和示例提示，帮助用户快速上手
def _render_quick_start() -> str:
    """Show quick start guide"""
    return """
>> Quick Start Guide:
   [E] Edit files:     edit_file.py or patch_file.py
   [S] Search code:    /grep <pattern> or grep_files tool
   [R] Run commands:   /cmd <command> or run_command tool
   [T] Think deeply:   Use sequential_thinking MCP tool
   [V] View skills:    /skills
   [H] Get help:       /help

>> Try saying:
   "Analyze this project structure"
   "Implement XX feature using TDD"
   "Systematically debug this bug"
   "Write a technical proposal"
"""


# 将新条目追加到对话记录中，自动分配递增的 ID，并支持不同类型的条目（用户、助手、工具等）
def _append_transcript(transcript: list[TranscriptEntry], **kwargs) -> None:
    transcript.append(TranscriptEntry(id=len(transcript) + 1, **kwargs))


# 创建一个简单的基于 CLI 的权限提示，用于非 TTY 回退场景，允许用户通过输入选择权限决策
def _make_cli_permission_prompt():
    """Create a simple CLI-based permission prompt for non-TTY fallback."""

    def _prompt(request: dict) -> dict:
        print(f"\n{request.get('summary', 'Permission Request')}")
        choices = request.get("choices", [])
        if choices:
            # 如果提供了选项，则列出选项并提示用户选择
            for choice in choices:
                print(f"  [{choice.get('key', '')}] {choice.get('label', '')}")
            answer = input("Choose: ").strip()
            for choice in choices:
                if answer == choice.get("key"):
                    return {"decision": choice.get("decision", "allow_once")}
        answer = input("Allow (y/n): ").strip().lower()
        return {"decision": "allow_once" if answer in ("y", "yes") else "deny_once"}

    return _prompt


# 将对话记录保存到指定路径，使用工具解析路径并写入格式化的文本内容，确保目录存在
def _save_transcript_file(cwd: str, permissions, transcript: list[TranscriptEntry], output_path: str) -> str:
    target = resolve_tool_path(ToolContext(cwd=cwd, permissions=permissions), output_path, "write")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(format_transcript_text(transcript), encoding="utf-8")
    return str(target)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "service":
        from pepsicode.service.cli import main as service_main

        raise SystemExit(service_main(sys.argv[2:]))

    # 解析命令行参数，支持恢复会话、列出会话、安装、验证配置和设置日志级别等功能
    parser = argparse.ArgumentParser(
        description="pepsicode - terminal coding agent",
        add_help=True,
    )
    from pepsicode.build_info import version_description

    parser.add_argument("--version", action="version", version=version_description())
    parser.add_argument(
        "--resume",
        nargs="?",
        const="latest",
        default=None,
        metavar="SESSION_ID",
        help="Resume a previous session (use 'latest' or session ID)",
    )
    parser.add_argument(
        "--list-sessions",
        action="store_true",
        help="List all saved sessions and exit",
    )
    parser.add_argument(
        "--session",
        default=None,
        metavar="SESSION_ID",
        help="Start with a specific session ID",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Run the interactive installer",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate configuration and exit",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging level (default: WARNING)",
    )

    args = parser.parse_args()

    # Initialize logging
    from pepsicode.logging_config import setup_logging

    # The interactive renderer owns the terminal; diagnostics remain in pepsicode.log.
    setup_logging(level=args.log_level, log_to_console=not sys.stdin.isatty())

    # Run config validation if requested
    if args.validate_config:
        from pepsicode.config import format_config_diagnostic

        print(format_config_diagnostic())
        return

    # Run installer if requested
    if args.install:
        from pepsicode.cli.install import main as install_main

        install_main()
        return

    cwd = str(Path.cwd())
    argv = sys.argv[1:]

    # 过滤掉以 "--" 开头的参数，传递剩余参数给管理命令处理器，如果匹配到管理命令则执行并退出
    management_argv = [a for a in argv if not a.startswith("--")]
    if maybe_handle_management_command(cwd, management_argv):
        return

    runtime = None
    try:
        # 尝试加载运行时配置，如果失败则捕获异常并显示警告信息，提示用户如何正确配置环境变量或设置文件
        runtime = load_runtime_config(cwd)
    except Exception as e:  # noqa: BLE001
        runtime = None
        print(
            f"⚠️  Warning: Failed to load runtime config: {e}\n",
            file=sys.stderr,
        )
        print(
            "📝 How to fix this:\n"
            "  1. Select a model ID returned by your provider's /models endpoint\n"
            "  2. Set your API key: export ANTHROPIC_API_KEY=<your-provider-key>\n"
            "  3. Or edit ~/.pepsi-code/settings.json:\n"
            '     {"model": "<provider-model-id>", "env": {"ANTHROPIC_BASE_URL": "<provider-api-url>", "ANTHROPIC_API_KEY": "<your-provider-key>"}}\n'
            "  4. Restart pepsicode\n"
            "  Or type /provider in pepsicode to set up DeepSeek (default), Kimi, GLM or Qwen.\n\n"
            "📖 For more info: https://github.com/peps1666/pepsicode\n"
            "   Falling back to mock model for now...\n",
            file=sys.stderr,
        )

    if runtime is not None and os.environ.get("PEPSI_CODE_MODEL_MODE") != "mock":
        refresh_model_catalog(runtime)

    prompt_handler = (
        _make_cli_permission_prompt() if sys.stdin.isatty() else None
    )  # 在非 TTY 环境中使用 CLI 权限提示，否则在 TTY 环境中可以使用更丰富的交互式权限界面
    # Shared observability objects: the cost tracker monitors API spending
    # (including sub-agent calls via the Task tool) and the trace manager
    # records a tree of sub-agent invocations for debugging and reporting.
    from pepsicode.llm.cost_tracker import CostTracker

    cost_tracker = CostTracker()
    trace_manager = TraceManager()
    tools = create_default_tool_registry(
        cwd, runtime=runtime, cost_tracker=cost_tracker, trace_manager=trace_manager
    )  # 创建工具注册表，传入当前工作目录和运行时配置，工具注册表负责管理可用的技能和 MCP 服务器
    from pepsicode.workspace_permissions import get_workspace_default

    permissions = PermissionManager(
        cwd,
        prompt=prompt_handler,
        mode=get_workspace_default(cwd),
        process_sandbox_mode=(runtime or {}).get("processSandboxMode", "danger-full-access"),
    )
    if sys.stdin.isatty() and not args.list_sessions:
        _prepare_tty_startup_permissions(permissions, cwd, args.resume)
    hook_engine = create_hook_engine(cwd, permissions)
    hook_engine.emit(
        HookEvent.STARTUP,
        HookContext(
            event=HookEvent.STARTUP,
            cwd=cwd,
            metadata={"permission_mode": permissions.mode.value, "agent_scope": "main"},
        ),
    )
    model: MockModelAdapter | AnthropicModelAdapter = (
        MockModelAdapter()
        if runtime is None or os.environ.get("PEPSI_CODE_MODEL_MODE") == "mock"
        else AnthropicModelAdapter(runtime, tools)
    )

    # Initialize ContextManager for context window management
    from pepsicode.context.context_manager import ContextManager, save_context_state
    from pepsicode.logging_config import get_logger

    logger = get_logger("main")
    context_mgr = None
    if runtime:
        context_mgr = ContextManager(model=runtime.get("model", "default"))
        from pepsicode.llm.model_settings import update_context_window

        update_context_window(runtime, context_mgr)
        # Let the context manager LLM-summarize old turns during compaction
        # when a real model is available (falls back to heuristics otherwise).
        summarize = getattr(model, "summarize", None)
        if summarize is not None:
            context_mgr.summarizer = summarize
        logger.info("Context manager initialized for model: %s", runtime.get("model", "unknown"))

    # One memory manager for the whole process.  File storage is the default;
    # PostgreSQL is used only when PEPSI_MEMORY_BACKEND or PEPSI_MEMORY_PG_*
    # is set.  The same instance is injected into every system prompt and into
    # tool calls so save_memory and /memory see the same entries.
    from pepsicode.context.memory import create_memory_manager

    memory_mgr = create_memory_manager(cwd)
    logger.info("Memory manager initialized")

    # Restore any persisted git worktree session.  If pepsicode was last run
    # inside a worktree (or the worktree was created and entered), this lets
    # us detect it and inform the user / agent.  We do NOT auto-switch cwd
    # because the user may have intentionally restarted from the main repo.
    worktree_session_hint = ""
    try:
        from pepsicode.worktree import WorktreeManager

        wt_manager = WorktreeManager(repo_root=cwd)
        restored = wt_manager.restore_session()
        if restored is not None:
            logger.info(
                "Restored worktree session: name=%s path=%s",
                restored.worktree_name,
                restored.worktree_path,
            )
            worktree_session_hint = (
                f"\n[worktree] Active session: '{restored.worktree_name}' at "
                f"{restored.worktree_path}\n"
                f"  Use /worktree exit {restored.worktree_name} to leave, "
                f"or target this path for file operations."
            )
    except Exception as e:  # noqa: BLE001
        logger.debug("Worktree session restore skipped: %s", e)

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
    elif not sys.stdin.isatty():
        # In pipe mode, show a minimal hint
        pass
    else:
        print("")

    try:
        if not sys.stdin.isatty():
            pipe_session = create_new_session(cwd)
            for raw_input in sys.stdin:
                user_input = raw_input.strip()
                if not user_input:
                    continue
                if user_input == "/exit":
                    break
                regenerated_prompt = None
                if user_input.split()[0] in {"/tree", "/fork", "/clone", "/retry"}:
                    from pepsicode.core.verification import snapshot_verification_state

                    record_messages(pipe_session, messages)
                    pipe_session.access_mode = permissions.access_mode.value
                    pipe_session.permission_mode = permissions.mode.value
                    pipe_session.plan_file_path = permissions.plan_file_path
                    pipe_session.verification_state = snapshot_verification_state(tools, runtime)
                    save_session(pipe_session)
                    parts = user_input.split()
                    try:
                        if len(parts) > (1 if parts[0] in {"/clone", "/retry"} else 2):
                            raise ValueError("Usage: /tree [id], /fork [user-id], /clone, /retry")
                        if parts[0] in {"/tree", "/fork"} and len(parts) == 1:
                            print(format_tree(pipe_session, users_only=parts[0] == "/fork"))
                            continue
                        if parts[0] == "/retry":
                            regenerated_prompt = prepare_regeneration(pipe_session)
                            user_input = regenerated_prompt.get("displayContent", regenerated_prompt["content"])
                        elif parts[0] == "/tree":
                            draft = checkout_entry(pipe_session, parts[1])
                            print(f"Branch selected. Draft: {draft}" if draft else "Branch selected.")
                        else:
                            pipe_session, draft = copy_session(
                                pipe_session, entry_id=parts[1] if len(parts) > 1 else None, clone=parts[0] == "/clone"
                            )
                            print(f"Session: {pipe_session.session_id}. Draft: {draft}")
                        messages = cast(list[ChatMessage], list(pipe_session.messages))
                        tools.restore_loaded_tools(pipe_session.loaded_tools)
                        if context_mgr:
                            context_mgr.select_branch([dict(message) for message in messages], cwd, permissions)
                        if runtime:
                            runtime.pop("_lastVerification", None)
                        save_session(pipe_session)
                        if not regenerated_prompt:
                            continue
                    except ValueError as error:
                        print(str(error))
                        continue
                hook_engine.emit(
                    HookEvent.USER_INPUT,
                    HookContext(
                        event=HookEvent.USER_INPUT,
                        cwd=cwd,
                        data={"user_input": user_input},
                        metadata={"permission_mode": permissions.mode.value, "agent_scope": "main"},
                    ),
                )
                if user_input == "/plan" or user_input.startswith("/plan "):
                    plan_path = permissions.enter_plan_mode()
                    task = user_input[len("/plan") :].strip()
                    print(f"Plan mode active. Plan file: {plan_path}")
                    if not task:
                        continue
                    user_input = task
                if user_input.startswith("/"):
                    try:
                        permissions.ensure_local_command_allowed(user_input)
                    except RuntimeError as error:
                        print(str(error))
                        continue
                if user_input.startswith("/transcript-save "):
                    output_path = user_input[len("/transcript-save ") :].strip()
                    if not output_path:
                        print("Usage: /transcript-save <path>")
                        continue
                    saved_path = _save_transcript_file(cwd, permissions, transcript, output_path)
                    print(f"Saved transcript to {saved_path}")
                    continue
                local_result = _handle_local_command(
                    user_input,
                    tools,
                    permissions,
                    hook_engine,
                    runtime=runtime,
                    model_adapter=model,
                    messages=messages,
                    context_manager=context_mgr,
                    cwd=cwd,
                )
                if local_result is not None:
                    _append_transcript(transcript, kind="user", body=user_input)
                    _append_transcript(transcript, kind="assistant", body=local_result)
                    print(local_result)
                    _print_hook_notifications(hook_engine)
                    continue
                shortcut = parse_local_tool_shortcut(user_input)
                if shortcut is not None:
                    _append_transcript(transcript, kind="user", body=user_input)
                    result = tools.execute(
                        shortcut["toolName"],
                        shortcut["input"],
                        context=ToolContext(cwd=cwd, permissions=permissions, hooks=hook_engine, memory=memory_mgr),
                    )
                    _append_transcript(
                        transcript,
                        kind="tool",
                        body=result.output,
                        toolName=shortcut["toolName"],
                        status="success" if result.ok else "error",
                    )
                    print(result.output)
                    _print_hook_notifications(hook_engine)
                    continue
                try:
                    prompt_message = regenerated_prompt or expand_prompt_command(user_input, cwd)
                except ValueError as error:
                    print(str(error))
                    continue
                _append_transcript(transcript, kind="user", body=user_input)
                messages.append(
                    cast(ChatMessage, prompt_message) if prompt_message else {"role": "user", "content": user_input}
                )
                history.append(user_input)
                save_history_entries(history)
                permissions.begin_turn()
                # 执行一个代理回合，传入当前消息、工具、权限和上下文管理器，获取新的消息列表
                with recording_session(pipe_session):
                    messages = run_verified_turn(
                        runtime=runtime,
                        runner=run_agent_turn,
                        model=model,
                        tools=tools,
                        messages=messages,
                        cwd=cwd,
                        permissions=permissions,
                        context_manager=context_mgr,
                        cost_tracker=cost_tracker,
                        hook_engine=hook_engine,
                        memory=memory_mgr,
                    )
                permissions.end_turn()
                record_messages(pipe_session, messages)
                from pepsicode.core.verification import snapshot_verification_state

                pipe_session.access_mode = permissions.access_mode.value
                pipe_session.permission_mode = permissions.mode.value
                pipe_session.plan_file_path = permissions.plan_file_path
                pipe_session.verification_state = snapshot_verification_state(tools, runtime)
                if runtime:
                    pipe_session.model_settings = model_settings_snapshot(runtime)
                save_session(pipe_session)

                # Log context usage after turn
                if context_mgr:
                    context_mgr.messages = [dict(message) for message in messages]
                    stats = context_mgr.get_stats()
                    logger.debug("After turn: %d tokens (%.0f%%)", stats.total_tokens, stats.usage_percentage)
                    save_context_state(context_mgr)
                last_assistant = next(
                    (message for message in reversed(messages) if message.get("role") == "assistant"), None
                )
                if last_assistant:
                    content = last_assistant.get("content", "")
                    _append_transcript(transcript, kind="assistant", body=content)
                    print(content)
                verification = (runtime or {}).get("_lastVerification")
                if verification and verification.get("reason_code") not in {"no_changes", "awaiting_user"}:
                    print(f"Verification [{verification['status']}]: {verification['reason']}")
                _print_hook_notifications(hook_engine)
            return
        # If we're in a TTY, run the full interactive app with the agent loop and rich UI
        run_tty_app(
            runtime=runtime,
            tools=tools,
            model=model,
            messages=messages,
            cwd=cwd,
            permissions=permissions,
            resume_session=args.resume,
            list_sessions_only=args.list_sessions,
            cost_tracker=cost_tracker,
            trace_manager=trace_manager,
            hook_engine=hook_engine,
            memory=memory_mgr,
        )
    except KeyboardInterrupt:
        if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
            print("\n\nInterrupted by user. Shutting down gracefully...")
    finally:
        # Graceful shutdown: clean up all resources
        from pepsicode.logging_config import get_logger

        logger = get_logger("main")
        logger.info("Shutting down...")

        try:
            hook_engine.emit(
                HookEvent.SHUTDOWN,
                HookContext(
                    event=HookEvent.SHUTDOWN,
                    cwd=cwd,
                    metadata={"permission_mode": permissions.mode.value, "agent_scope": "main"},
                ),
            )
            hook_engine.close()
            _print_hook_notifications(hook_engine)
        except Exception as e:  # noqa: BLE001
            logger.warning("Error shutting down hooks: %s", e)

        # Restore Windows console mode (prevents ^[[A after exit)
        try:
            from pepsicode.tui.screen import _restore_windows_console_mode

            _restore_windows_console_mode()
        except Exception as error:
            logging.getLogger(__name__).debug("Terminal cleanup failed during shutdown (%s)", type(error).__name__)

        # Dispose tools (closes MCP connections)
        try:
            try:
                tools.dispose()
            finally:
                permissions.close()
            logger.info("Tools disposed successfully")
        except Exception as e:
            logger.warning("Error disposing tools: %s", e)

        logger.info("Shutdown complete")


if __name__ == "__main__":
    main()
