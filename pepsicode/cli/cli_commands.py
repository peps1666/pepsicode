from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pepsicode.cli.model_commands import handle_model_command
from pepsicode.cli.prompt_commands import PromptCommandCatalog
from pepsicode.config import (
    CLAUDE_SETTINGS_PATH,
    PEPSI_CODE_MCP_PATH,
    PEPSI_CODE_PERMISSIONS_PATH,
    PEPSI_CODE_SETTINGS_PATH,
    load_runtime_config,
)
from pepsicode.hooks.loader import LOCAL_HOOKS_FILE, PROJECT_HOOKS_FILE, USER_HOOKS_PATH


@dataclass(frozen=True, slots=True)
class SlashCommand:
    name: str
    usage: str
    description: str
    category: str = "General"
    source: str = "builtin"
    is_prompt: bool = False

    @property
    def completion_text(self) -> str:
        if self.name == "/image":
            return "/image "
        return self.name if self.is_prompt or self.name in {"/tree", "/fork", "/resume", "/hooks"} else self.usage


SLASH_COMMANDS = [
    SlashCommand(n, u, d, cat)
    for cat, items in (
        (
            "Session",
            (
                ("/help", "/help", "Show available slash commands."),
                ("/exit", "/exit", "Exit pepsi-code."),
                ("/clear", "/clear", "Clear the current transcript view."),
                ("/history", "/history", "Show recent prompt history."),
                ("/retry", "/retry", "在新分支重新生成上一条用户消息的回答，保留原路线。"),
                ("/tree", "/tree", "选择当前会话的对话位置，文件保持当前状态。"),
                ("/agents", "/agents", "查看 Agent 执行状态，可指定执行 ID 或分页偏移。"),
                ("/panel", "/panel [on|off|auto]", "切换右侧面板（Todo 与子 Agent 状态）。"),
                ("/answer", "/answer ", "用问题 ID 回复 Agent 提问。"),
                ("/fork", "/fork", "选择一条用户消息创建独立会话。"),
                ("/clone", "/clone", "将当前对话路线复制为新会话。"),
                ("/plan", "/plan [task]", "Enter read-only Plan mode."),
                ("/resume", "/resume", "选择并恢复已保存的会话。"),
                ("/transcript-save", "/transcript-save <path>", "Save transcript to a text file."),
                ("/image", "/image <path> [question]", "Send a local image with an optional question."),
                ("/paste-image", "/paste-image", "Attach an image from the local clipboard."),
            ),
        ),
        (
            "Tools",
            (
                ("/tools", "/tools", "List tools available to the coding agent."),
                ("/hooks", "/hooks", "选择查看或管理 Hooks。"),
                ("/skills", "/skills", "List discovered SKILL.md workflows."),
                (
                    "/skills",
                    "/skills install <owner/repo> <skill> [--global]",
                    "Install a skill; use find-skills as a shortcut.",
                ),
                ("/commands", "/commands [reload]", "List Markdown prompt commands and loading errors."),
                ("/mcp", "/mcp", "Show MCP servers and connection state."),
                ("/cmd", "/cmd [cwd::]<command> [args...]", "Run an allowed development command."),
            ),
        ),
        (
            "Status",
            (
                ("/status", "/status", "Show application state summary."),
                ("/model", "/model", "Show the current model."),
                ("/model", "/model list", "List configured model candidates and reasoning levels."),
                ("/model", "/model refresh", "从当前 API 重新读取模型名称与能力。"),
                ("/provider", "/provider", "选择模型服务商及其模型，支持添加自定义厂商。"),
                ("/provider", "/provider add", "逐步配置自定义厂商：地址、Key、模型和保存。"),
                ("/effort", "/effort", "选择思考强度，查看所有档位与当前值。"),
                ("/cost", "/cost [--detailed]", "Show API cost and usage report."),
                ("/context", "/context", "Show context window usage."),
                ("/tasks", "/tasks", "Show current task list."),
                ("/memory", "/memory", "Show memory system status."),
                ("/config", "/config", "Show configuration diagnostics."),
                ("/config-paths", "/config-paths", "Show settings file paths."),
                ("/permissions", "/permissions", "选择权限模式，√ 标记当前模式。"),
                ("/permissions", "/permissions default", "选择此工作区新会话的默认权限。"),
                ("/verify", "/verify [auto|adaptive|always|off]", "查看或切换任务测试收尾模式。"),
            ),
        ),
        (
            "Files",
            (
                ("/ls", "/ls [path]", "List files in a directory."),
                ("/grep", "/grep <pattern>::[path]", "Search text in files."),
                ("/read", "/read <path>", "Read a file directly."),
                ("/write", "/write <path>::<content>", "Write a file directly."),
                ("/edit", "/edit <path>::<search>::<replace>", "Edit a file by exact replacement."),
                ("/patch", "/patch <path>::<search1>::<replace1>...", "Apply multiple replacements to one file."),
                ("/modify", "/modify <path>::<content>", "Replace a file with reviewable diff."),
            ),
        ),
        (
            "Worktree",
            (
                ("/worktree", "/worktree", "List active git worktrees."),
                ("/worktree", "/worktree status", "Show detailed worktree session status."),
                ("/worktree", "/worktree create <name> [base]", "Create a new isolated worktree."),
                ("/worktree", "/worktree enter", "选择要进入的 worktree。"),
                ("/worktree", "/worktree exit", "选择要退出的 worktree 和处理方式。"),
                ("/worktree", "/worktree cleanup [max_age_hours]", "Remove stale ephemeral worktrees."),
            ),
        ),
    )
    for n, u, d in items
]


@lru_cache(maxsize=32)
def _prompt_catalog(cwd: str, home: str, reserved: tuple[str, ...]) -> PromptCommandCatalog:
    return PromptCommandCatalog(cwd, home, set(reserved))


def prompt_catalog(cwd: str | None = None, *, refresh: bool = False) -> PromptCommandCatalog:
    reserved = tuple(sorted({c.name for c in SLASH_COMMANDS} | {"/queue"}))
    return _prompt_catalog(str(Path(cwd or Path.cwd()).resolve()), str(Path.home().resolve()), reserved).refresh(
        force=refresh
    )


def get_slash_commands(cwd: str | None = None) -> list[SlashCommand]:
    return [
        *SLASH_COMMANDS,
        *(
            SlashCommand(c.name, c.metadata.usage, c.description, "Custom", c.source, True)
            for c in prompt_catalog(cwd).commands.values()
        ),
    ]


def expand_prompt_command(user_input: str, cwd: str):
    return prompt_catalog(cwd).expand(user_input) if user_input.startswith("/") else None


def format_prompt_commands(cwd: str | None = None, *, refresh: bool = False) -> str:
    catalog = prompt_catalog(cwd, refresh=refresh)
    lines = [
        "Markdown prompt commands (.pepsi-code/commands/*.md):",
        *(f"{c.metadata.usage} — {c.description} [{c.source}]\n  {c.path}" for c in catalog.commands.values()),
    ]
    if not catalog.commands:
        lines.append("No custom commands discovered.")
    if catalog.diagnostics:
        lines.extend(["Loading errors:", *catalog.diagnostics])
    return "\n".join(lines)


def format_slash_commands(cwd: str | None = None) -> str:
    lines = [
        "═══════════════════════════════════════════════════════════════════════════",
        "║ \U0001f4ce Available Commands                                  ║",
        "╟───────────────────────────────────────────────────────────────────────────╢",
    ]
    groups: dict[str, list[SlashCommand]] = {}
    for cmd in SLASH_COMMANDS:
        groups.setdefault(cmd.category, []).append(cmd)
    for group_name, cmds in groups.items():
        lines.append(f"║ {group_name:<54}║")
        lines.extend(f"║ {f'    {c.usage}':<20} {c.description:<33} ║" for c in cmds)
        lines.append("╟───────────────────────────────────────────────────────────────────────────╢")
    lines.extend(
        [
            "║ \U0001f4a1 Tips:                                              ║",
            "║ - Use Tab to autocomplete commands                    ║",
            "║ - Prefix with / to access any command                 ║",
            "║ - Type naturally - I'll understand Chinese & English  ║",
            "╚═══════════════════════════════════════════════════════════════════════════╝",
        ]
    )
    return "\n".join(lines) + "\n\n" + format_prompt_commands(cwd)


def find_matching_slash_commands(user_input: str, cwd: str | None = None) -> list[str]:
    return [
        c.usage
        for c in get_slash_commands(cwd)
        if c.usage.startswith(user_input) and not (c.is_prompt and any(ch.isspace() for ch in user_input))
    ]


def complete_slash_command(line: str, cwd: str | None = None) -> tuple[list[str], str]:
    cmds = get_slash_commands(cwd)
    hits = [c.completion_text for c in cmds if c.usage.startswith(line)]
    return (hits or [c.completion_text for c in cmds], line)


def try_handle_local_command(
    user_input: str,
    tools=None,
    permissions=None,
    *,
    runtime=None,
    model_adapter=None,
    messages=None,
    context_manager=None,
    cwd=None,
) -> str | None:
    parts = user_input.split()
    head = parts[0] if parts else ""
    if head in {"/model", "/effort", "/provider"}:
        if permissions is not None:
            try:
                permissions.ensure_local_command_allowed(user_input)
            except RuntimeError as error:
                return str(error)
        return handle_model_command(
            user_input, runtime=runtime, model_adapter=model_adapter, messages=messages, context_manager=context_manager
        )
    if user_input in {"/", "/help"}:
        return format_slash_commands(cwd)
    if head == "/commands":
        return (
            format_prompt_commands(cwd, refresh=True)
            if parts in (["/commands"], ["/commands", "reload"])
            else "Usage: /commands [reload]"
        )
    if user_input == "/config-paths":
        return (
            f"pepsi-code settings: {PEPSI_CODE_SETTINGS_PATH}\n"
            f"pepsi-code permissions: {PEPSI_CODE_PERMISSIONS_PATH}\n"
            f"pepsi-code mcp: {PEPSI_CODE_MCP_PATH}\n"
            f"user hooks: {USER_HOOKS_PATH}\n"
            f"project hooks: {PROJECT_HOOKS_FILE}\n"
            f"local hooks: {LOCAL_HOOKS_FILE}\n"
            f"compat fallback: {CLAUDE_SETTINGS_PATH}"
        )
    if head == "/verify":
        if runtime is None:
            return "Runtime configuration unavailable."
        if len(parts) > 2 or (len(parts) == 2 and parts[1] not in ("auto", "adaptive", "always", "off")):
            return "Usage: /verify [auto|adaptive|always|off]"
        if len(parts) == 2:
            runtime["verificationMode"] = parts[1]
        cur = runtime.get("verificationMode", "always" if runtime.get("verifierEnabled") else "auto")
        return (
            f"测试收尾模式: {cur}\n"
            "auto / adaptive · 按需自适应：开发改动按涉及包跑测试，日常聊天与纯文档修改不跑测试\n"
            "always · 强制验收：每轮强制执行项目验证与任务验收\n"
            "off · 关闭自动验证：仅在存在显式验收条件时执行检查"
        )
    if head == "/permissions":
        if permissions is None:
            return "Permissions unavailable."
        if len(parts) >= 2 and parts[1] == "default":
            if len(parts) != 3:
                return "Usage: /permissions default [ask|auto|full_access]"
            from pepsicode.workspace_permissions import set_workspace_default

            try:
                set_workspace_default(permissions.workspace_root, parts[2])
            except ValueError as error:
                return str(error)
            except OSError as error:
                return f"保存工作区默认权限失败：{error}"
            return f"工作区新会话默认权限已设为 {parts[2]}；当前会话不变。"
        if len(parts) > 1:
            if len(parts) != 2 or parts[1] not in {"ask", "auto", "full_access"}:
                return "Usage: /permissions [ask|auto|full_access]"
            try:
                permissions.set_access_mode(parts[1])
            except ValueError:
                return "Usage: /permissions [ask|auto|full_access]"
        return (
            f"权限模式: {permissions.access_mode.value}\n"
            "ask · 每次询问：编辑文件、执行本地命令、项目外访问和外部工具均需确认\n"
            "auto · 自动审批：项目内编辑与常规命令自动放行；高风险命令、项目外访问和外部工具需确认\n"
            "full_access · 完全信任（高风险）：文件、命令与外部工具均免确认\n"
            f"permission store: {PEPSI_CODE_PERMISSIONS_PATH}"
        )
    if head == "/worktree":
        return _handle_worktree_command(user_input, cwd=cwd)
    if user_input == "/skills":
        skills = tools.refresh_skills(cwd or str(Path.cwd())) if tools else []
        if not skills:
            return "No skills discovered. Install with /skills install find-skills, or add <name>/SKILL.md under .pepsi-code/skills, .claude/skills or .agents/skills (project or home directory)."
        return "\n".join(f"{s['name']}  {s['description']}  [{s['source']}]" for s in skills)
    if parts[:2] == ["/skills", "install"]:
        from pepsicode.cli.local_tool_shortcuts import SKILL_INSTALL_USAGE, skill_install_shortcut

        if skill_install_shortcut(user_input) is None:
            return SKILL_INSTALL_USAGE
    if user_input == "/config":
        from pepsicode.config import format_config_diagnostic

        return format_config_diagnostic()
    if user_input == "/memory":
        try:
            import os

            from pepsicode.context.memory import MemoryScope, create_memory_manager

            mgr = create_memory_manager(os.getcwd())
            stats = mgr.get_stats()
            scopes = (MemoryScope.USER, MemoryScope.PROJECT, MemoryScope.LOCAL)
            counts = {s: stats.get(s.value, {}).get("entries", 0) for s in scopes}
            lines = [
                "Memory System Status",
                "=" * 40,
                "",
                *(f"{s.value.title()} memory: {c} entries" for s, c in counts.items()),
                f"Total: {sum(counts.values())} entries",
                "",
                "Recent Entries:",
            ]
            recent = sorted(
                (e for s in MemoryScope for e in mgr.memories[s].entries), key=lambda e: e.created_at, reverse=True
            )[:10]
            lines.extend(f"  - {e.id} {e.content[:80]}" + (f" [{', '.join(e.tags)}]" if e.tags else "") for e in recent)
            if not recent:
                lines.append("  No entries yet")
            return "\n".join(lines)
        except Exception as e:
            return f"Error loading memory: {e}"
    if user_input == "/context":
        try:
            from pepsicode.context.context_manager import load_context_state

            ctx = load_context_state()
            return (
                ctx.format_context_details()
                if ctx
                else "No context state available. Context tracking starts after first turn."
            )
        except Exception as e:
            return f"Error loading context: {e}"
    if user_input == "/mcp":
        servers = tools.get_mcp_servers() if tools else []
        if not servers:
            return "No MCP servers configured. Add mcpServers to ~/.pepsi-code/settings.json, ~/.pepsi-code/mcp.json, or project .mcp.json."
        return "\n".join(
            f"{s['name']}  status={s['status']}  tools={s['toolCount']}"
            + (f"  resources={s['resourceCount']}" if s.get("resourceCount") is not None else "")
            + (f"  prompts={s['promptCount']}" if s.get("promptCount") is not None else "")
            + (f"  protocol={s['protocol']}" if s.get("protocol") else "")
            + (f"  error={s['error']}" if s.get("error") else "")
            for s in servers
        )
    if user_input == "/status":
        try:
            rt = runtime if runtime is not None else load_runtime_config()
        except Exception as error:  # noqa: BLE001
            return f"runtime not configured: {error}"
        lines = [
            f"model: {rt['model']}",
            f"reasoning effort: {rt.get('reasoningEffort', 'default')}",
            f"baseUrl: {rt['baseUrl']}",
            f"auth: {'ANTHROPIC_AUTH_TOKEN' if rt.get('authToken') else 'ANTHROPIC_API_KEY'}",
            f"mcp servers: {len(rt.get('mcpServers', {}))}",
            rt.get("sourceSummary", "active session settings"),
        ]
        if permissions is not None:
            lines.append(f"permission mode: {permissions.mode.value}")
            if permissions.plan_file_path:
                lines.append(f"plan file: {permissions.plan_file_path}")
        return "\n".join(lines)
    return None


def _handle_worktree_command(user_input: str, cwd: str | None = None) -> str:
    import os

    from pepsicode.worktree import WorktreeError, WorktreeManager

    parts = user_input.split()
    sub = parts[1] if len(parts) > 1 else "list"
    try:
        manager = WorktreeManager(repo_root=cwd or os.getcwd())
        manager.restore_session()
    except Exception as e:  # noqa: BLE001
        return f"Failed to initialize worktree manager: {e}"
    try:
        if sub in ("list", ""):
            if not (wts := manager.list_worktrees()):
                return "No active worktrees.\nUsage: /worktree create <name> [base_branch]"
            lines = ["Active worktrees:", ""]
            for wt in wts:
                m = " *" if (manager.current_session and manager.current_session.worktree_name == wt.name) else "  "
                lines.append(
                    f"{m}{wt.name}\n      path:   {wt.path}\n      branch: {wt.branch}\n      head:   {wt.head_commit[:12] if wt.head_commit else '(unknown)'}"
                )
            return "\n".join(lines)
        if sub == "status":
            import json

            return json.dumps(manager.status(), indent=2, ensure_ascii=False)
        if sub == "create":
            if len(parts) < 3:
                return "Usage: /worktree create <name> [base_branch]"
            wt = manager.create(parts[2], base_branch=parts[3] if len(parts) > 3 else "HEAD")
            return f"Created worktree '{wt.name}':\n  path:   {wt.path}\n  branch: {wt.branch}\n  based:  {wt.based_on}\n  head:   {wt.head_commit[:12] if wt.head_commit else '(unknown)'}"
        if sub == "enter":
            if len(parts) < 3:
                return "Usage: /worktree enter <name>"
            s = manager.enter(parts[2])
            return (
                f"Entered worktree '{parts[2]}'.\n  worktree path:  {s.worktree_path}\n  original cwd:   {s.original_cwd}\n"
                f"  original branch: {s.original_branch}\n\nNote: pepsicode's cwd is not changed automatically. Use the worktree path above for subsequent file operations."
            )
        if sub == "exit":
            if len(parts) < 3:
                return "Usage: /worktree exit <name> [keep|remove]"
            action = parts[3] if len(parts) > 3 else "keep"
            if action not in ("keep", "remove"):
                return "action must be 'keep' or 'remove'"
            manager.exit(parts[2], action=action)
            return f"Exited worktree '{parts[2]}' ({'worktree removed' if action == 'remove' else 'worktree kept on disk'})."
        if sub == "cleanup":
            from pepsicode.worktree.cleanup import cleanup_stale_worktrees

            max_age = int(parts[2]) if len(parts) > 2 else 24
            return f"Cleaned up {cleanup_stale_worktrees(manager, cutoff_hours=max_age)} stale worktree(s) older than {max_age}h."
        return f"Unknown subcommand: {sub}\nAvailable: list, status, create, enter, exit, cleanup"
    except WorktreeError as e:
        return f"Worktree error: {e}"
    except Exception as e:  # noqa: BLE001
        return f"Unexpected error: {e}"
