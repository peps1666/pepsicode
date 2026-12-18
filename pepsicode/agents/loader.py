"""Hot-reloadable markdown-driven agent definitions."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepsicode.agents.parser import parse_frontmatter
from pepsicode.core.sub_agents import AgentDefinition, AgentType

_BUILTIN_TYPES: dict[str, AgentType] = {
    "explore": AgentType.EXPLORE,
    "plan": AgentType.PLAN,
    "general": AgentType.GENERAL,
    "verification": AgentType.GENERAL,
}
_VALID_AGENT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_VALID_FIELDS = {
    "name",
    "displayName",
    "description",
    "model",
    "maxTurns",
    "max_turns",
    "isReadOnly",
    "is_read_only",
    "allowedTools",
    "allowed_tools",
    "tools",
    "disallowedTools",
    "disallowed_tools",
}


@dataclass
class _CacheEntry:
    definition: AgentDefinition
    mtime: float
    path: str


class AgentLoader:
    def __init__(self, cwd: str | Path) -> None:
        self._cwd, self._cache, self._lock = Path(cwd), {}, threading.Lock()
        self._builtin_dir = Path(__file__).parent / "builtins"

    def get(self, name: str) -> AgentDefinition | None:
        normalized = name.strip().lower()
        if (
            not normalized
            or _VALID_AGENT_NAME.fullmatch(normalized) is None
            or (path := self._resolve(normalized)) is None
        ):
            return None
        with self._lock:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                return None
            cached = self._cache.get(normalized)
            if cached is not None and cached.mtime == mtime and cached.path == str(path):
                return cached.definition
            if (definition := self._load_file(path, normalized)) is not None:
                self._cache[normalized] = _CacheEntry(definition=definition, mtime=mtime, path=str(path))
            return definition

    def list_names(self) -> list[str]:
        return sorted(
            {
                e.stem.lower()
                for root in self._roots()
                if root.exists()
                for e in root.iterdir()
                if e.suffix == ".md" and e.is_file()
            }
        )

    def _roots(self) -> list[Path]:
        return [self._cwd / ".pepsi-code" / "agents", Path.home() / ".pepsi-code" / "agents", self._builtin_dir]

    def _resolve(self, name: str) -> Path | None:
        if name in _BUILTIN_TYPES:
            return self._builtin_dir / f"{name}.md"
        return next((c for root in self._roots() if (c := root / f"{name}.md").exists()), None)

    def _load_file(self, path: Path, name: str) -> AgentDefinition | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        fm, body = parse_frontmatter(raw)
        if not fm:
            fm, body = {}, raw
        definition = self._build_definition(name, fm, body)
        definition.source = str(path)
        return definition

    def _build_definition(self, name: str, fm: dict[str, Any], body: str) -> AgentDefinition:
        if unknown_fields := set(fm) - _VALID_FIELDS:
            raise ValueError(f"Agent {name}: unknown fields: {', '.join(sorted(unknown_fields))}")

        def _get(*keys: str, default: Any = None) -> Any:
            return next((fm[k] for k in keys if k in fm), default)

        def _tool_list(label: str, *keys: str) -> list[str]:
            val = _get(*keys, default=[])
            val = [val] if isinstance(val, str) else val
            if not isinstance(val, list) or not all(isinstance(t, str) for t in val):
                raise ValueError(f"Agent {name}: {label} must be a list of tool names")
            return val

        display_name = str(_get("name", "displayName", default=name.title()))
        max_turns = _get("maxTurns", "max_turns", default=10)
        is_read_only = _get("isReadOnly", "is_read_only", default=False)
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or not 1 <= max_turns <= 100:
            raise ValueError(f"Agent {name}: maxTurns must be an integer from 1 to 100")
        if not isinstance(is_read_only, bool):
            raise ValueError(f"Agent {name}: isReadOnly must be a boolean")
        allowed_tools = _tool_list("allowedTools", "allowedTools", "allowed_tools", "tools")
        disallowed_tools = _tool_list("disallowedTools", "disallowedTools", "disallowed_tools")
        from pepsicode.agents.runner import sub_agent_tool_pool

        known = {t.name for t in sub_agent_tool_pool().list()} | {"notebook_edit", "agent_report"}
        if unknown := (set(allowed_tools) | set(disallowed_tools)) - known:
            raise ValueError(f"Agent {name}: unknown tools: {', '.join(sorted(unknown))}")
        if name not in _BUILTIN_TYPES and not allowed_tools:
            raise ValueError(f"Agent {name}: custom agents must specify allowedTools")
        return AgentDefinition(
            type=_BUILTIN_TYPES.get(name, AgentType.GENERAL),
            name=display_name,
            description=str(_get("description", default="")),
            system_prompt_template=body.strip() or f"You are {display_name}.",
            allowed_tools=allowed_tools,
            disallowed_tools=disallowed_tools,
            model=str(_get("model", default="inherit")),
            max_turns=max_turns,
            is_read_only=is_read_only,
        )


_default_loader: AgentLoader | None = None
_default_loader_cwd: str | None = None
_default_lock = threading.Lock()


def get_default_loader(cwd: str | Path) -> AgentLoader:
    global _default_loader, _default_loader_cwd
    cwd_str = str(cwd)
    with _default_lock:
        if _default_loader is None or _default_loader_cwd != cwd_str:
            _default_loader, _default_loader_cwd = AgentLoader(cwd), cwd_str
        return _default_loader


__all__ = ["AgentLoader", "get_default_loader"]
