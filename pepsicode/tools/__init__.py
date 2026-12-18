from __future__ import annotations

import json
from dataclasses import asdict
from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pepsicode.tooling import ToolRegistry

# Static built-in tool symbols in registration order: (export_name, submodule_suffix).
_BUILTIN_TOOLS = (
    ("ask_user_tool", "ask_user"),
    ("task_state_tool", "task_state"),
    ("execution_status_tool", "execution_status"),
    ("exit_plan_mode_tool", "exit_plan_mode"),
    ("list_files_tool", "list_files"),
    ("grep_files_tool", "grep_files"),
    ("read_file_tool", "read_file"),
    ("read_context_artifact_tool", "read_context_artifact"),
    ("write_file_tool", "write_file"),
    ("delete_file_tool", "delete_file"),
    ("modify_file_tool", "modify_file"),
    ("edit_file_tool", "edit_file"),
    ("patch_file_tool", "patch_file"),
    ("run_command_tool", "run_command"),
    ("run_with_debug_tool", "run_with_debug"),
    ("web_fetch_tool", "web_fetch"),
    ("web_search_tool", "web_search"),
    ("api_tester_tool", "api_tester"),
    ("todo_write_tool", "todo_write"),
    ("save_memory_tool", "save_memory"),
    ("search_memory_tool", "save_memory"),
    ("forget_memory_tool", "save_memory"),
    ("git_tool", "git"),
    ("worktree_tool", "worktree"),
    ("notebook_edit_tool", "notebook_edit"),
    ("find_symbols_tool", "code_nav"),
    ("find_references_tool", "code_nav"),
    ("get_ast_info_tool", "code_nav"),
    ("multi_edit_tool", "multi_edit"),
    ("code_review_tool", "code_review"),
    ("file_tree_tool", "file_tree"),
    ("diff_viewer_tool", "diff_viewer"),
    ("test_runner_tool", "test_runner"),
    ("db_explorer_tool", "db_explorer"),
    ("docker_helper_tool", "docker_helper"),
    ("governance_audit_tool", "governance_audit_tool"),
)

_EXPORTS = {
    "TraceManager": "pepsicode.agents.trace",
    "discover_skills": "pepsicode.context.skills",
    "LanguageServers": "pepsicode.intelligence.lsp",
    "create_mcp_backed_tools": "pepsicode.mcp",
    "ToolCapability": "pepsicode.tooling",
    "ToolRegistry": "pepsicode.tooling",
    "create_agent_status": "pepsicode.tools.agent_status",
    "create_code_intelligence_tools": "pepsicode.tools.code_intelligence",
    "create_load_skill_tool": "pepsicode.tools.load_skill",
    "create_task_tool": "pepsicode.tools.task",
    **{name: f"pepsicode.tools.{mod}" for name, mod in _BUILTIN_TOOLS},
}

_READ_ONLY_TOOLS = {
    ("pepsicode.tools.list_files", "list_files"),
    ("pepsicode.tools.grep_files", "grep_files"),
    ("pepsicode.tools.read_file", "read_file"),
    ("pepsicode.tools.web_fetch", "web_fetch"),
    ("pepsicode.tools.web_search", "web_search"),
    ("pepsicode.tools.code_nav", "find_symbols"),
    ("pepsicode.tools.code_nav", "find_references"),
    ("pepsicode.tools.code_nav", "get_ast_info"),
    ("pepsicode.tools.code_review", "code_review"),
    ("pepsicode.tools.file_tree", "file_tree"),
    ("pepsicode.tools.diff_viewer", "diff_viewer"),
    ("pepsicode.tools.governance_audit_tool", "governance_audit"),
    ("pepsicode.tools.save_memory", "search_memory"),
}

_MINIMAL_CORE_TOOLS = {
    "read_file",
    "write_file",
    "edit_file",
    "run_command",
    "grep_files",
    "list_files",
    "read_context_artifact",
    "ask_user",
    "exit_plan_mode",
    "load_skill",
}


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def create_default_tool_registry(
    cwd: str,
    runtime: dict | None = None,
    *,
    cost_tracker: Any | None = None,
    trace_manager: Any | None = None,
    on_agent_tool_event: Any | None = None,
) -> ToolRegistry:
    from pepsicode.agents.trace import TraceManager
    from pepsicode.context.skills import discover_skills
    from pepsicode.intelligence.lsp import LanguageServers
    from pepsicode.mcp import create_mcp_backed_tools
    from pepsicode.tooling import ToolRegistry
    from pepsicode.tools.agent_status import create_agent_status
    from pepsicode.tools.code_intelligence import create_code_intelligence_tools
    from pepsicode.tools.load_skill import create_load_skill_tool
    from pepsicode.tools.task import create_task_tool

    cfg = runtime or {}
    trace_manager = trace_manager or TraceManager()
    skills = [asdict(skill) for skill in discover_skills(cwd)]
    mcp = create_mcp_backed_tools(cwd=cwd, mcp_servers=dict(cfg.get("mcpServers", {})) if runtime else {})
    languages = LanguageServers(cwd, cfg.get("languageServers"))

    def dispose():
        try:
            languages.close()
        finally:
            mcp["dispose"]()

    mode = cfg.get("toolLoading", "auto")
    if not isinstance(mode, str) or mode not in {"auto", "eager", "lazy", "minimal"}:
        dispose()
        raise ValueError("toolLoading must be auto, eager, lazy, or minimal")
    if mode == "auto" and cfg.get("toolDiscoveryEnabled", True) is False:
        mode = "eager"
    core_tools = cfg.get("toolCoreTools")
    if mode == "minimal" and core_tools is None:
        core_tools = set(_MINIMAL_CORE_TOOLS)
    static_tools = [getattr(import_module(f"pepsicode.tools.{mod}"), name) for name, mod in _BUILTIN_TOOLS]
    idx_code_nav = next(i for i, t in enumerate(static_tools) if t.name == "get_ast_info") + 1
    tools = [
        static_tools[0],
        create_agent_status(trace_manager),
        *static_tools[1:idx_code_nav],
        *create_code_intelligence_tools(languages),
        *static_tools[idx_code_nav:],
        create_task_tool(
            cwd, runtime, cost_tracker=cost_tracker, trace_manager=trace_manager, on_tool_event=on_agent_tool_event
        ),
        create_load_skill_tool(cwd),
        *mcp["tools"],
    ]
    registry = ToolRegistry(
        tools,
        skills=skills,
        mcp_servers=mcp["servers"],
        disposer=dispose,
        deferred=mode != "eager",
        core_tools=core_tools,
        search_aliases=cfg.get("toolSearchAliases"),
    )
    if mode == "auto":
        from pepsicode.context.tokens import DEFAULT_CONTEXT_WINDOWS, estimate_tokens
        from pepsicode.llm.model_settings import model_capabilities

        window = (
            model_capabilities(cfg, cfg.get("model", "default")).get("contextWindow")
            or DEFAULT_CONTEXT_WINDOWS["default"]
        )
        schema_text = json.dumps(
            [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in registry.list()],
            ensure_ascii=False,
        )
        mode = "eager" if estimate_tokens(schema_text) <= min(12_000, window * 0.15) else "lazy"
    if mode == "eager":
        registry.load_all_tools()
    return registry
