"""Layered tool filtering for sub-agents."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pepsicode.core.sub_agents import AgentDefinition
    from pepsicode.tooling import ToolRegistry

GLOBAL_DISALLOWED: frozenset[str] = frozenset({"task", "ask_user"})
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "list_files",
        "grep_files",
        "file_tree",
        "find_symbols",
        "find_references",
        "get_ast_info",
        "agent_report",
    }
)


def resolve_agent_tools(parent_registry: ToolRegistry, definition: AgentDefinition) -> ToolRegistry:
    from pepsicode.tooling import ToolRegistry

    available = {t.name: t for t in parent_registry.list() if t.name not in GLOBAL_DISALLOWED}
    if getattr(definition, "is_read_only", False):
        available = {n: t for n, t in available.items() if n in READ_ONLY_TOOLS}
    for name in getattr(definition, "disallowed_tools", None) or ():
        available.pop(name, None)
    if allowed := getattr(definition, "allowed_tools", None):
        keep = set(allowed)
        available = {n: t for n, t in available.items() if n in keep}
    return ToolRegistry(list(available.values()))


__all__ = ["GLOBAL_DISALLOWED", "READ_ONLY_TOOLS", "resolve_agent_tools"]
