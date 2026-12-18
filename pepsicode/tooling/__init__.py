"""Tool registry and compatibility imports for its public data types."""

from __future__ import annotations

import json as json
import logging as logging
import math as math
import re as re
import threading
import uuid as uuid
from collections import Counter as Counter
from collections.abc import Callable
from contextlib import nullcontext as nullcontext
from dataclasses import dataclass as dataclass
from dataclasses import field as field
from enum import Enum as Enum
from functools import wraps as wraps
from typing import Any
from typing import Protocol as Protocol

from pepsicode.cancellation import TurnCancelledError as TurnCancelledError
from pepsicode.llm.cost_tracker import BudgetExceededError as BudgetExceededError
from pepsicode.tooling.definition import Runner as Runner
from pepsicode.tooling.definition import ToolDefinition
from pepsicode.tooling.definition import Validator as Validator
from pepsicode.tooling.discovery import ToolDiscovery
from pepsicode.tooling.executor import ToolExecutor
from pepsicode.tooling.executor import logger as logger
from pepsicode.tooling_types import BackgroundTaskResult as BackgroundTaskResult
from pepsicode.tooling_types import ToolCapability as ToolCapability
from pepsicode.tooling_types import ToolContext as ToolContext
from pepsicode.tooling_types import ToolResult as ToolResult
from pepsicode.tooling_types import ToolStatus as ToolStatus

__all__ = [
    "Any",
    "BackgroundTaskResult",
    "BudgetExceededError",
    "Callable",
    "Counter",
    "Enum",
    "Protocol",
    "Runner",
    "ToolCapability",
    "ToolContext",
    "ToolDefinition",
    "ToolRegistry",
    "ToolResult",
    "ToolStatus",
    "TurnCancelledError",
    "Validator",
    "dataclass",
    "field",
    "json",
    "logger",
    "logging",
    "math",
    "nullcontext",
    "re",
    "threading",
    "uuid",
    "wraps",
]


class ToolRegistry(ToolDiscovery, ToolExecutor):
    def __init__(
        self,
        tools: list[ToolDefinition],
        skills: list[dict[str, Any]] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        disposer: Callable[[], Any] | None = None,
        deferred: bool = False,
        core_tools: set[str] | None = None,
        search_aliases: dict[str, str | list[str]] | None = None,
    ) -> None:
        inherited_search = any(
            tool.name == "search_tools" and isinstance(getattr(tool.run, "__self__", None), ToolRegistry)
            for tool in tools
        )
        # Filtered/copied registries must never retain a search callable bound
        # to the parent registry, which could advertise removed capabilities.
        if inherited_search:
            tools = [
                tool
                for tool in tools
                if not (tool.name == "search_tools" and isinstance(getattr(tool.run, "__self__", None), ToolRegistry))
            ]
        if deferred and any(tool.name == "search_tools" for tool in tools):
            raise ValueError("search_tools is reserved when deferred tool discovery is enabled")
        self._tools = list(tools)
        self._tool_map = {tool.name: tool for tool in self._tools}
        self._skills = skills or []
        self._mcp_servers = mcp_servers or []
        self._disposer = disposer
        self._lock = threading.RLock()
        self.mutation_count = 0
        self.verified_mutation_count = 0
        self.mutated_paths: list[str | None] = []
        self.deferred = deferred
        self._configure_discovery(deferred, inherited_search, core_tools, search_aliases)

    def list(self) -> list[ToolDefinition]:
        return list(self._tools)

    def get_skills(self) -> list[dict[str, Any]]:
        return list(self._skills)

    def refresh_skills(self, cwd: str) -> list[dict[str, Any]]:
        from dataclasses import asdict

        from pepsicode.context.skills import discover_skills

        skills = [asdict(skill) for skill in discover_skills(cwd)]
        with self._lock:
            self._skills = skills
        return self.get_skills()

    def get_mcp_servers(self) -> list[dict[str, Any]]:
        return list(self._mcp_servers)

    def record_mutations(self, count: int, paths: list[str | None] | None = None) -> None:
        with self._lock:
            self.mutation_count += count
            if paths is not None:
                self.mutated_paths.extend(paths)

    def find(self, name: str) -> ToolDefinition | None:
        tool = self._tool_map.get(name)
        if tool is not None:
            return tool
        if len(self._tool_map) != len(self._tools):
            self._tool_map = {item.name: item for item in self._tools}
            return self._tool_map.get(name)
        return None

    def dispose(self) -> None:
        if self._disposer is not None:
            self._disposer()
