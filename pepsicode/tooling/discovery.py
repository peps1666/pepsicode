"""Deferred catalog search and loaded-tool persistence."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from pepsicode.tooling.definition import ToolDefinition
from pepsicode.tooling_types import ToolCapability, ToolContext, ToolResult


class ToolDiscovery:
    def _configure_discovery(self, deferred, inherited_search, core_tools, search_aliases) -> None:
        self._search_aliases = {
            "数据库": "database sql db",
            "浏览器": "browser playwright",
            "测试": "test pytest",
            "代码": "code symbols references",
            "记忆": "memory",
            "容器": "docker",
            "版本": "git",
            "审查": "review",
            "网页": "web browser",
            "搜索": "search grep",
        }
        if search_aliases is not None:
            if not isinstance(search_aliases, dict) or not all(
                isinstance(key, str)
                and key
                and (isinstance(value, str) or isinstance(value, list) and all(isinstance(term, str) for term in value))
                for key, value in search_aliases.items()
            ):
                raise ValueError("toolSearchAliases must map phrases to strings or string arrays")
            self._search_aliases.update(search_aliases)
        if core_tools is not None and (
            not isinstance(core_tools, (set, list, tuple)) or not all(isinstance(name, str) for name in core_tools)
        ):
            raise ValueError("toolCoreTools must be an array of tool names")
        core = (
            core_tools
            if core_tools is not None
            else {
                "read_file",
                "read_context_artifact",
                "list_files",
                "grep_files",
                "edit_file",
                "write_file",
                "run_command",
                "ask_user",
                "exit_plan_mode",
                "task",
                "todo_write",
                "load_skill",
                "code_intelligence",
            }
        )
        self._loaded = [tool.name for tool in self._tools if not deferred or tool.name in core or tool.always_loaded]
        if deferred or inherited_search:
            self._tools.append(
                ToolDefinition(
                    name="search_tools",
                    description="Find and load tools by capability, metadata, service or exact name. Use query '*' to browse the complete catalog, and offset to page through matches. Matching tools become callable on the next request.",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                            "offset": {"type": "integer", "minimum": 0},
                        },
                        "required": ["query"],
                    },
                    validator=self._validate_search,
                    run=self._search,
                    capabilities={ToolCapability.READ_ONLY},
                )
            )
            self._loaded.append("search_tools")
        self._initial_loaded = list(self._loaded)

    @staticmethod
    def _validate_search(value: Any) -> dict:
        if not isinstance(value, dict) or not isinstance(value.get("query"), str) or not value["query"].strip():
            raise ValueError("query must be a non-empty string")
        limit = value.get("limit", 5)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ValueError("limit must be an integer from 1 to 10")
        offset = value.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return {"query": value["query"].strip(), "limit": limit, "offset": offset}

    def _search(self, value: dict, _context: ToolContext) -> ToolResult:
        query = value["query"].lower()
        for term, expansion in self._search_aliases.items():
            if term.casefold() in value["query"].casefold():
                query += " " + (expansion if isinstance(expansion, str) else " ".join(expansion)).lower()
        terms = set(re.findall(r"[\w]+", query.replace("_", " ")))
        documents = [
            (
                tool,
                Counter(
                    re.findall(
                        r"[\w]+",
                        (
                            tool.name.replace("_", " ")
                            + " "
                            + tool.description
                            + " "
                            + " ".join(tool.tags + tool.aliases)
                            + " "
                            + " ".join(tool.input_schema.get("properties", {}))
                        )
                        .replace("_", " ")
                        .lower(),
                    )
                ),
            )
            for tool in self._tools
            if tool.name != "search_tools"
        ]
        ranked = []
        for tool, frequencies in documents:
            score = 1.0 if value["query"] == "*" else 0.0
            for term in terms:
                frequency = frequencies[term]
                if frequency:
                    count = sum(term in doc for _, doc in documents)
                    score += (
                        math.log(1 + (len(documents) - count + 0.5) / (count + 0.5)) * frequency / (frequency + 1.2)
                    )
                    if term in tool.name.lower():
                        score += 2
            if value["query"].lower() in [name.lower() for name in [tool.name, *tool.aliases]]:
                score += 100
            if score:
                ranked.append((score, tool))
        ranked.sort(key=lambda item: (-item[0], item[1].name))
        start = value["offset"]
        selected = [tool for _, tool in ranked[start : start + value["limit"]]]
        with self._lock:
            added = []
            for tool in selected:
                if tool.name not in self._loaded:
                    self._loaded.append(tool.name)
                    added.append(tool.name)
            if added:
                from pepsicode.core.session import save_session
                from pepsicode.core.session_tree import current_session
                from pepsicode.execution.runtime import current_scope

                scope = current_scope()
                session = current_session() if scope is None or scope.parent_task_id is None else None
                if session is not None:
                    previous = session.loaded_tools
                    try:
                        session.loaded_tools = self.loaded_tool_names()
                        save_session(session)
                    except Exception:
                        session.loaded_tools = previous
                        self._loaded = [name for name in self._loaded if name not in added]
                        raise
                if scope:
                    scope.record("model/prefix-break", reason="tool-discovery", added_count=len(added))
        return ToolResult(
            ok=True,
            output=(
                "\n".join(f"{tool.name}: {tool.description}" for tool in selected)
                + f"\nShowing {start + 1}-{start + len(selected)} of {len(ranked)} matches; next offset: {start + len(selected)}"
                if selected
                else "No matching tools at this offset. Try query '*' to browse, another keyword, or offset 0."
            ),
        )

    def model_tools(self, messages: list[dict] | None = None) -> list[ToolDefinition]:
        """Expose loaded schemas, retaining previously used tools after resume."""
        with self._lock:
            for message in messages or []:
                names = [message.get("toolName")]
                content = message.get("content")
                if isinstance(content, list):
                    names.extend(
                        block.get("name")
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "tool_use"
                    )
                for name in names:
                    if name and name not in self._loaded and self.find(name) is not None:
                        self._loaded.append(name)
            loaded = set(self._loaded)
            result = [tool for tool in self._tools if tool.name in loaded]
            from pepsicode.core.session import save_session
            from pepsicode.core.session_tree import current_session
            from pepsicode.execution.runtime import current_scope

            scope = current_scope()
            session = current_session() if scope is None or scope.parent_task_id is None else None
            names = [tool.name for tool in result]
            if session is not None and session.loaded_tools != names:
                previous = session.loaded_tools
                try:
                    session.loaded_tools = names
                    save_session(session)
                except Exception:
                    session.loaded_tools = previous
                    raise
            return result

    def loaded_tool_names(self) -> list[str]:
        with self._lock:
            loaded = set(self._loaded)
            return [tool.name for tool in self._tools if tool.name in loaded]

    def restore_loaded_tools(self, names: list[str] | None) -> None:
        with self._lock:
            available = {tool.name for tool in self._tools}
            self._loaded = [name for name in (self._initial_loaded if names is None else names) if name in available]

    def load_all_tools(self) -> None:
        with self._lock:
            self._loaded = [tool.name for tool in self._tools]
            self._initial_loaded = list(self._loaded)
