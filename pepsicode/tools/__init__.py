from __future__ import annotations

import json
from dataclasses import asdict
from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pepsicode.tooling import ToolRegistry

# Preserve package-level imports without loading unrelated tool modules.
_EXPORTS = {
    "TraceManager": "pepsicode.agents.trace",
    "discover_skills": "pepsicode.context.skills",
    "LanguageServers": "pepsicode.intelligence.lsp",
    "create_mcp_backed_tools": "pepsicode.mcp",
    "ToolCapability": "pepsicode.tooling",
    "ToolRegistry": "pepsicode.tooling",
    "create_agent_status": "pepsicode.tools.agent_status",
    "api_tester_tool": "pepsicode.tools.api_tester",
    "ask_user_tool": "pepsicode.tools.ask_user",
    "create_code_intelligence_tools": "pepsicode.tools.code_intelligence",
    "find_references_tool": "pepsicode.tools.code_nav",
    "find_symbols_tool": "pepsicode.tools.code_nav",
    "get_ast_info_tool": "pepsicode.tools.code_nav",
    "code_review_tool": "pepsicode.tools.code_review",
    "db_explorer_tool": "pepsicode.tools.db_explorer",
    "delete_file_tool": "pepsicode.tools.delete_file",
    "diff_viewer_tool": "pepsicode.tools.diff_viewer",
    "docker_helper_tool": "pepsicode.tools.docker_helper",
    "edit_file_tool": "pepsicode.tools.edit_file",
    "execution_status_tool": "pepsicode.tools.execution_status",
    "exit_plan_mode_tool": "pepsicode.tools.exit_plan_mode",
    "file_tree_tool": "pepsicode.tools.file_tree",
    "git_tool": "pepsicode.tools.git",
    "governance_audit_tool": "pepsicode.tools.governance_audit_tool",
    "grep_files_tool": "pepsicode.tools.grep_files",
    "list_files_tool": "pepsicode.tools.list_files",
    "create_load_skill_tool": "pepsicode.tools.load_skill",
    "modify_file_tool": "pepsicode.tools.modify_file",
    "multi_edit_tool": "pepsicode.tools.multi_edit",
    "notebook_edit_tool": "pepsicode.tools.notebook_edit",
    "patch_file_tool": "pepsicode.tools.patch_file",
    "read_context_artifact_tool": "pepsicode.tools.read_context_artifact",
    "read_file_tool": "pepsicode.tools.read_file",
    "run_command_tool": "pepsicode.tools.run_command",
    "run_with_debug_tool": "pepsicode.tools.run_with_debug",
    "forget_memory_tool": "pepsicode.tools.save_memory",
    "save_memory_tool": "pepsicode.tools.save_memory",
    "search_memory_tool": "pepsicode.tools.save_memory",
    "create_task_tool": "pepsicode.tools.task",
    "task_state_tool": "pepsicode.tools.task_state",
    "test_runner_tool": "pepsicode.tools.test_runner",
    "todo_write_tool": "pepsicode.tools.todo_write",
    "web_fetch_tool": "pepsicode.tools.web_fetch",
    "web_search_tool": "pepsicode.tools.web_search",
    "worktree_tool": "pepsicode.tools.worktree",
    "write_file_tool": "pepsicode.tools.write_file",
}

# These built-in runners receive read-only capability lazily when instantiated.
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
    from pepsicode.tools.api_tester import api_tester_tool
    from pepsicode.tools.ask_user import ask_user_tool
    from pepsicode.tools.code_intelligence import create_code_intelligence_tools
    from pepsicode.tools.code_nav import find_references_tool, find_symbols_tool, get_ast_info_tool
    from pepsicode.tools.code_review import code_review_tool
    from pepsicode.tools.db_explorer import db_explorer_tool
    from pepsicode.tools.delete_file import delete_file_tool
    from pepsicode.tools.diff_viewer import diff_viewer_tool
    from pepsicode.tools.docker_helper import docker_helper_tool
    from pepsicode.tools.edit_file import edit_file_tool
    from pepsicode.tools.execution_status import execution_status_tool
    from pepsicode.tools.exit_plan_mode import exit_plan_mode_tool
    from pepsicode.tools.file_tree import file_tree_tool
    from pepsicode.tools.git import git_tool
    from pepsicode.tools.governance_audit_tool import governance_audit_tool
    from pepsicode.tools.grep_files import grep_files_tool
    from pepsicode.tools.list_files import list_files_tool
    from pepsicode.tools.load_skill import create_load_skill_tool
    from pepsicode.tools.modify_file import modify_file_tool
    from pepsicode.tools.multi_edit import multi_edit_tool
    from pepsicode.tools.notebook_edit import notebook_edit_tool
    from pepsicode.tools.patch_file import patch_file_tool
    from pepsicode.tools.read_context_artifact import read_context_artifact_tool
    from pepsicode.tools.read_file import read_file_tool
    from pepsicode.tools.run_command import run_command_tool
    from pepsicode.tools.run_with_debug import run_with_debug_tool
    from pepsicode.tools.save_memory import forget_memory_tool, save_memory_tool, search_memory_tool
    from pepsicode.tools.task import create_task_tool
    from pepsicode.tools.task_state import task_state_tool
    from pepsicode.tools.test_runner import test_runner_tool
    from pepsicode.tools.todo_write import todo_write_tool
    from pepsicode.tools.web_fetch import web_fetch_tool
    from pepsicode.tools.web_search import web_search_tool
    from pepsicode.tools.worktree import worktree_tool
    from pepsicode.tools.write_file import write_file_tool

    trace_manager = trace_manager or TraceManager()
    skills = [asdict(skill) for skill in discover_skills(cwd)]
    mcp = create_mcp_backed_tools(cwd=cwd, mcp_servers=dict(runtime.get("mcpServers", {})) if runtime else {})
    languages = LanguageServers(cwd, (runtime or {}).get("languageServers"))

    def dispose():
        try:
            languages.close()
        finally:
            mcp["dispose"]()

    mode = (runtime or {}).get("toolLoading", "auto")
    if not isinstance(mode, str) or mode not in {"auto", "eager", "lazy", "minimal"}:
        dispose()
        raise ValueError("toolLoading must be auto, eager, lazy, or minimal")
    if mode == "auto" and (runtime or {}).get("toolDiscoveryEnabled", True) is False:
        mode = "eager"
    core_tools = (runtime or {}).get("toolCoreTools")
    if mode == "minimal" and core_tools is None:
        core_tools = {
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
    registry = ToolRegistry(
        [
            # User interaction
            ask_user_tool,
            create_agent_status(trace_manager),
            task_state_tool,
            execution_status_tool,
            exit_plan_mode_tool,
            # File operations
            list_files_tool,
            grep_files_tool,
            read_file_tool,
            read_context_artifact_tool,
            write_file_tool,
            delete_file_tool,
            modify_file_tool,
            edit_file_tool,
            patch_file_tool,
            # Command execution
            run_command_tool,
            run_with_debug_tool,
            # Web tools
            web_fetch_tool,
            web_search_tool,
            api_tester_tool,
            # Task management
            todo_write_tool,
            # Memory (agent-initiated persistent memory writes)
            save_memory_tool,
            search_memory_tool,
            forget_memory_tool,
            # Git workflow
            git_tool,
            # Worktree isolation
            worktree_tool,
            # Notebook editing
            notebook_edit_tool,
            # Code intelligence
            find_symbols_tool,
            find_references_tool,
            get_ast_info_tool,
            *create_code_intelligence_tools(languages),
            multi_edit_tool,
            code_review_tool,
            # Visualization
            file_tree_tool,
            diff_viewer_tool,
            # Testing & Debugging
            test_runner_tool,
            # Database & Docker (NEW!)
            db_explorer_tool,
            docker_helper_tool,
            # Governance audit
            governance_audit_tool,
            # Sub-agent delegation (isolated context).  Passing the shared
            # cost_tracker and trace_manager makes sub-agent token usage and
            # tool calls visible to the parent session's budget guard and the
            # trace tree.
            create_task_tool(
                cwd,
                runtime,
                cost_tracker=cost_tracker,
                trace_manager=trace_manager,
                on_tool_event=on_agent_tool_event,
            ),
            # Skills
            create_load_skill_tool(cwd),
            # MCP tools
            *mcp["tools"],
        ],
        skills=skills,
        mcp_servers=mcp["servers"],
        disposer=dispose,
        deferred=mode != "eager",
        core_tools=core_tools,
        search_aliases=(runtime or {}).get("toolSearchAliases"),
    )
    if mode == "auto":
        from pepsicode.context.tokens import DEFAULT_CONTEXT_WINDOWS, estimate_tokens
        from pepsicode.llm.model_settings import model_capabilities

        model = (runtime or {}).get("model", "default")
        window = model_capabilities(runtime or {}, model).get("contextWindow") or DEFAULT_CONTEXT_WINDOWS["default"]
        schema_text = json.dumps(
            [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in registry.list()],
            ensure_ascii=False,
        )
        mode = "eager" if estimate_tokens(schema_text) <= min(12_000, window * 0.15) else "lazy"
    if mode == "eager":
        registry.load_all_tools()
    return registry
