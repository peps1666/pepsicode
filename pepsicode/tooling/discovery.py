"""Deferred catalog search and loaded-tool persistence."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from pepsicode.tooling.definition import ToolDefinition
from pepsicode.tooling_types import ToolCapability, ToolContext, ToolResult

_DEFAULT_ALIASES = {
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
_DEFAULT_CORE = {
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


def _persist_loaded(names: list[str], on_error=None):
    from pepsicode.core.session import save_session
    from pepsicode.core.session_tree import current_session
    from pepsicode.execution.runtime import current_scope

    scope = current_scope()
    session = current_session() if scope is None or scope.parent_task_id is None else None
    if session is not None and session.loaded_tools != names:
        previous = session.loaded_tools
        try:
            session.loaded_tools = names
            save_session(session)
        except Exception:
            session.loaded_tools = previous
            if on_error:
                on_error()
            raise
    return scope


class ToolDiscovery:
    def _configure_discovery(self, deferred, inherited_search, core_tools, search_aliases) -> None:
        self._search_aliases = dict(_DEFAULT_ALIASES)
        if search_aliases is not None:
            if not isinstance(search_aliases, dict) or not all(
                isinstance(k, str)
                and k
                and (isinstance(v, str) or isinstance(v, list) and all(isinstance(t, str) for t in v))
                for k, v in search_aliases.items()
            ):
                raise ValueError("toolSearchAliases must map phrases to strings or string arrays")
            self._search_aliases.update(search_aliases)
        if core_tools is not None and (
            not isinstance(core_tools, (set, list, tuple)) or not all(isinstance(n, str) for n in core_tools)
        ):
            raise ValueError("toolCoreTools must be an array of tool names")
        core = _DEFAULT_CORE if core_tools is None else core_tools
        self._loaded = [t.name for t in self._tools if not deferred or t.name in core or t.always_loaded]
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
        limit, offset = value.get("limit", 5), value.get("offset", 0)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ValueError("limit must be an integer from 1 to 10")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return {"query": value["query"].strip(), "limit": limit, "offset": offset}

    def _search(self, value: dict, _context: ToolContext) -> ToolResult:
        raw_q, query = value["query"], value["query"].lower()
        for term, exp in self._search_aliases.items():
            if term.casefold() in raw_q.casefold():
                query += " " + (exp if isinstance(exp, str) else " ".join(exp)).lower()
        terms = set(re.findall(r"[\w]+", query.replace("_", " ")))
        docs = [
            (
                t,
                Counter(
                    re.findall(
                        r"[\w]+",
                        f"{t.name} {t.description} {' '.join(t.tags + t.aliases)} {' '.join(t.input_schema.get('properties', {}))}".replace(
                            "_", " "
                        ).lower(),
                    )
                ),
            )
            for t in self._tools
            if t.name != "search_tools"
        ]
        ranked = []
        for t, freqs in docs:
            score = 1.0 if raw_q == "*" else 0.0
            for term in terms:
                if freq := freqs[term]:
                    cnt = sum(term in doc for _, doc in docs)
                    score += math.log(1 + (len(docs) - cnt + 0.5) / (cnt + 0.5)) * freq / (freq + 1.2) + (
                        2 if term in t.name.lower() else 0
                    )
            if raw_q.lower() in [n.lower() for n in [t.name, *t.aliases]]:
                score += 100
            if score:
                ranked.append((score, t))
        ranked.sort(key=lambda item: (-item[0], item[1].name))
        start = value["offset"]
        selected = [t for _, t in ranked[start : start + value["limit"]]]
        with self._lock:
            added = [t.name for t in selected if t.name not in self._loaded]
            if added:
                self._loaded.extend(added)
                scope = _persist_loaded(
                    self.loaded_tool_names(),
                    on_error=lambda: setattr(self, "_loaded", [n for n in self._loaded if n not in added]),
                )
                if scope:
                    scope.record("model/prefix-break", reason="tool-discovery", added_count=len(added))
        return ToolResult(
            ok=True,
            output=(
                "\n".join(f"{t.name}: {t.description}" for t in selected)
                + f"\nShowing {start + 1}-{start + len(selected)} of {len(ranked)} matches; next offset: {start + len(selected)}"
                if selected
                else "No matching tools at this offset. Try query '*' to browse, another keyword, or offset 0."
            ),
        )

    def model_tools(self, messages: list[dict] | None = None) -> list[ToolDefinition]:
        with self._lock:
            for msg in messages or []:
                names = [msg.get("toolName")]
                if isinstance(content := msg.get("content"), list):
                    names.extend(b.get("name") for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
                for name in names:
                    if name and name not in self._loaded and self.find(name) is not None:
                        self._loaded.append(name)
            loaded = set(self._loaded)
            result = [t for t in self._tools if t.name in loaded]
            _persist_loaded([t.name for t in result])
            return result

    def loaded_tool_names(self) -> list[str]:
        with self._lock:
            loaded = set(self._loaded)
            return [t.name for t in self._tools if t.name in loaded]

    def restore_loaded_tools(self, names: list[str] | None) -> None:
        with self._lock:
            available = {t.name for t in self._tools}
            self._loaded = [n for n in (self._initial_loaded if names is None else names) if n in available]

    def load_all_tools(self) -> None:
        with self._lock:
            self._loaded = [t.name for t in self._tools]
            self._initial_loaded = list(self._loaded)
