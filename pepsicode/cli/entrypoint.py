"""Startup and shutdown presentation for the terminal entrypoint."""

from __future__ import annotations

import argparse
import os
import sys

from pepsicode.logging_config import get_logger


def _print_hook_notifications(hook_engine) -> None:
    if hook_engine is None:
        return
    for notification in hook_engine.drain_notifications():
        marker = "ok" if notification.success else "error"
        print(f"[hook:{notification.hook_id} {marker}] {notification.output}")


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


def parse_args() -> argparse.Namespace:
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
        "--acp",
        action="store_true",
        help="Run as an Agent Client Protocol (ACP) stdio server for IDEs",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging level (default: WARNING)",
    )

    return parser.parse_args()


def report_config_failure(error: Exception) -> None:
    print(
        f"⚠️  Warning: Failed to load runtime config: {error}\n",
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


def restore_worktree_hint(cwd: str) -> str:
    logger = get_logger("main")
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
    return worktree_session_hint


def shutdown_runtime(cwd, tools, permissions, hook_engine, print_notifications=_print_hook_notifications) -> None:
    from pepsicode.logging_config import get_logger

    logger = get_logger("main")
    logger.info("Shutting down...")

    try:
        from pepsicode.hooks import HookEvent
        from pepsicode.runtime_bootstrap import emit_runtime_hook

        emit_runtime_hook(hook_engine, HookEvent.SHUTDOWN, cwd, permissions)
        hook_engine.close()
        print_notifications(hook_engine)
    except Exception as e:  # noqa: BLE001
        logger.warning("Error shutting down hooks: %s", e)

    # Restore Windows console mode (prevents ^[[A after exit)
    try:
        from pepsicode.tui.screen import _restore_windows_console_mode

        _restore_windows_console_mode()
    except Exception:
        pass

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
