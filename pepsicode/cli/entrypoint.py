"""Startup and shutdown presentation for the terminal entrypoint."""

from __future__ import annotations

import argparse
import os
import sys

from pepsicode.logging_config import get_logger


def _print_hook_notifications(hook_engine) -> None:
    if hook_engine is None:
        return
    for n in hook_engine.drain_notifications():
        print(f"[hook:{n.hook_id} {'ok' if n.success else 'error'}] {n.output}")


def _render_banner(runtime: dict | None, cwd: str, permission_summary: list[str], counts: dict[str, int]) -> str:
    lines = ["pepsicode - terminal coding agent"]
    if os.environ.get("PEPSI_CODE_VERBOSE", "") == "1":
        lines.extend(
            [
                f"  Model: {runtime['model'] if runtime else 'unconfigured'}",
                f"  CWD:   {cwd}",
                *(f"  {p}" for p in permission_summary[:2]),
                f"  Skills: {counts['skillCount']} | MCP: {counts['mcpCount']} | Transcript: {counts['transcriptCount']}",
            ]
        )
    return "\n".join(lines)


def _render_quick_start() -> str:
    return (
        "\n>> Quick Start Guide:\n"
        "   [E] Edit files:     edit_file.py or patch_file.py\n"
        "   [S] Search code:    /grep <pattern> or grep_files tool\n"
        "   [R] Run commands:   /cmd <command> or run_command tool\n"
        "   [T] Think deeply:   Use sequential_thinking MCP tool\n"
        "   [V] View skills:    /skills\n"
        "   [H] Get help:       /help\n\n"
        ">> Try saying:\n"
        '   "Analyze this project structure"\n'
        '   "Implement XX feature using TDD"\n'
        '   "Systematically debug this bug"\n'
        '   "Write a technical proposal"\n'
    )


def parse_args() -> argparse.Namespace:
    from pepsicode.build_info import version_description

    p = argparse.ArgumentParser(description="pepsicode - terminal coding agent", add_help=True)
    p.add_argument("--version", action="version", version=version_description())
    p.add_argument(
        "--resume",
        nargs="?",
        const="latest",
        default=None,
        metavar="SESSION_ID",
        help="Resume a previous session (use 'latest' or session ID)",
    )
    p.add_argument("--list-sessions", action="store_true", help="List all saved sessions and exit")
    p.add_argument("--session", default=None, metavar="SESSION_ID", help="Start with a specific session ID")
    p.add_argument("--install", action="store_true", help="Run the interactive installer")
    p.add_argument("--validate-config", action="store_true", help="Validate configuration and exit")
    p.add_argument("--acp", action="store_true", help="Run as an Agent Client Protocol (ACP) stdio server for IDEs")
    p.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging level (default: WARNING)",
    )
    return p.parse_args()


def report_config_failure(error: Exception) -> None:
    print(f"⚠️  Warning: Failed to load runtime config: {error}\n", file=sys.stderr)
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
    try:
        from pepsicode.worktree import WorktreeManager

        if (r := WorktreeManager(repo_root=cwd).restore_session()) is not None:
            logger.info("Restored worktree session: name=%s path=%s", r.worktree_name, r.worktree_path)
            return f"\n[worktree] Active session: '{r.worktree_name}' at {r.worktree_path}\n  Use /worktree exit {r.worktree_name} to leave, or target this path for file operations."
    except Exception as e:  # noqa: BLE001
        logger.debug("Worktree session restore skipped: %s", e)
    return ""


def shutdown_runtime(cwd, tools, permissions, hook_engine, print_notifications=_print_hook_notifications) -> None:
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
    try:
        from pepsicode.tui.screen import _restore_windows_console_mode

        _restore_windows_console_mode()
    except Exception:
        pass
    try:
        try:
            tools.dispose()
        finally:
            permissions.close()
        logger.info("Tools disposed successfully")
    except Exception as e:
        logger.warning("Error disposing tools: %s", e)
    logger.info("Shutdown complete")
