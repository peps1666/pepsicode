import json
from dataclasses import asdict
from typing import Any

from pepsicode.agents.trace import TraceManager
from pepsicode.context.skills import discover_skills
from pepsicode.intelligence.lsp import LanguageServers
from pepsicode.mcp import create_mcp_backed_tools
from pepsicode.tooling import ToolCapability, ToolRegistry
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

_READ_ONLY_TOOLS = (
    list_files_tool,
    grep_files_tool,
    read_file_tool,
    web_fetch_tool,
    web_search_tool,
    find_symbols_tool,
    find_references_tool,
    get_ast_info_tool,
    code_review_tool,
    file_tree_tool,
    diff_viewer_tool,
    governance_audit_tool,
    search_memory_tool,
)
for _tool in _READ_ONLY_TOOLS:
    _tool.capabilities.add(ToolCapability.READ_ONLY)


def create_default_tool_registry(
    cwd: str,
    runtime: dict | None = None,
    *,
    cost_tracker: Any | None = None,
    trace_manager: Any | None = None,
    on_agent_tool_event: Any | None = None,
) -> ToolRegistry:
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
        from pepsicode.context.context_manager import DEFAULT_CONTEXT_WINDOWS, estimate_tokens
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
