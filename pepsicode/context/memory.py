"""Layered memory system for cross-session knowledge retention."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from pepsicode.config import PEPSI_CODE_DIR
from pepsicode.context.tokens import estimate_tokens

logger = logging.getLogger(__name__)


class MemoryScope(str, Enum):
    USER = "user"
    PROJECT = "project"
    LOCAL = "local"


_SCOPE_NAMES = {
    MemoryScope.USER: "User Memory",
    MemoryScope.PROJECT: "Project Memory",
    MemoryScope.LOCAL: "Local Memory",
}


@dataclass
class MemoryEntry:
    id: str
    scope: MemoryScope
    category: str
    content: str
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    tags: list[str] = field(default_factory=list)
    usage_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope.value,
            "category": self.category,
            "content": self.content,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "tags": self.tags,
            "usage_count": self.usage_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MemoryEntry:
        return cls(
            id=data["id"],
            scope=MemoryScope(data.get("scope", "user")),
            category=data.get("category", "general"),
            content=data["content"],
            created_at=data.get("created_at", time.time()),
            updated_at=data.get("updated_at", time.time()),
            tags=data.get("tags", []),
            usage_count=data.get("usage_count", 0),
        )


@dataclass
class MemoryFile:
    scope: MemoryScope
    entries: list[MemoryEntry] = field(default_factory=list)
    max_entries: int = 200
    max_size_bytes: int = 25 * 1024

    @property
    def size_bytes(self) -> int:
        return sum(len(e.content) for e in self.entries)

    def add_entry(self, entry: MemoryEntry) -> None:
        self.entries.append(entry)
        self._enforce_limits()

    def update_entry(
        self, entry_id: str, content: str, category: str | None = None, tags: list[str] | None = None
    ) -> bool:
        for entry in self.entries:
            if entry.id == entry_id:
                entry.content = content
                if category is not None:
                    entry.category = category
                if tags is not None:
                    entry.tags = tags
                entry.updated_at = time.time()
                return True
        return False

    def delete_entry(self, entry_id: str) -> bool:
        for i, entry in enumerate(self.entries):
            if entry.id == entry_id:
                self.entries.pop(i)
                return True
        return False

    def search(self, query: str) -> list[MemoryEntry]:
        q = query.lower()
        return [
            e
            for e in self.entries
            if q in e.content.lower() or q in e.category.lower() or any(q in t.lower() for t in e.tags)
        ]

    def _enforce_limits(self) -> None:
        while len(self.entries) > self.max_entries or (self.size_bytes > self.max_size_bytes and self.entries):
            self.entries.pop(0)

    def format_as_markdown(self, include_header: bool = True, include_ids: bool = False) -> str:
        lines = (
            [f"# {_SCOPE_NAMES[self.scope]}", "", f"*Last updated: {time.strftime('%Y-%m-%d %H:%M')}*", ""]
            if include_header
            else []
        )
        categories: dict[str, list[MemoryEntry]] = {}
        for entry in self.entries:
            categories.setdefault(entry.category, []).append(entry)
        for category, entries in categories.items():
            lines.extend([f"## {category.title()}", ""])
            for e in entries:
                tags_str = f" `{' '.join(e.tags)}`" if e.tags else ""
                lines.append(f"- {f'{e.id} ' if include_ids else ''}{e.content}{tags_str}")
            lines.append("")
        return "\n".join(lines)


@dataclass
class MemoryPaths:
    user_memory: Path
    project_memory: Path
    local_memory: Path

    @classmethod
    def for_workspace(cls, workspace: str) -> MemoryPaths:
        ws = Path(workspace)
        return cls(PEPSI_CODE_DIR / "memory", ws / ".pepsi-code-memory", ws / ".pepsi-code-memory-local")


from pepsicode.context.memory_store import MemoryStore  # noqa: E402


class MemoryManager:
    def __init__(self, workspace: str, store: MemoryStore | None = None):
        self.workspace = workspace
        self.paths = MemoryPaths.for_workspace(workspace)
        self.memories: dict[MemoryScope, MemoryFile] = {s: MemoryFile(scope=s) for s in MemoryScope}
        from pepsicode.context.memory_store import FileMemoryStore

        self._file_store = store if isinstance(store, FileMemoryStore) else FileMemoryStore(workspace, paths=self.paths)
        self.store: MemoryStore = store if store is not None else self._file_store
        self._load_all()

    def _load_all(self) -> None:
        for scope in MemoryScope:
            self._load_scope(scope)

    def _load_scope(self, scope: MemoryScope) -> None:
        self.memories[scope].entries.extend(self.store.load_scope(scope))

    def _save_scope(self, scope: MemoryScope) -> None:
        entries = self.memories[scope].entries
        self.store.save_scope(scope, entries)
        if self.store is not self._file_store:
            try:
                self._file_store.save_scope(scope, entries)
            except Exception:  # noqa: BLE001
                from pepsicode.execution.runtime import current_tool_context

                if current_tool_context() is not None:
                    raise

    def add_entry(self, scope: MemoryScope, category: str, content: str, tags: list[str] | None = None) -> MemoryEntry:
        cat_key, content_key = category.strip(), content.strip()
        for existing in self.memories[scope].entries:
            if existing.category.strip() == cat_key and existing.content.strip() == content_key:
                existing.updated_at = time.time()
                self._save_scope(scope)
                return existing
        entry = MemoryEntry(
            id=f"{scope.value}-{int(time.time())}-{len(self.memories[scope].entries)}",
            scope=scope,
            category=category,
            content=content,
            tags=tags or [],
        )
        self.memories[scope].add_entry(entry)
        self._save_scope(scope)
        return entry

    def update_entry(
        self,
        scope: MemoryScope,
        entry_id: str,
        content: str,
        category: str | None = None,
        tags: list[str] | None = None,
    ) -> bool:
        if self.memories[scope].update_entry(entry_id, content, category=category, tags=tags):
            self._save_scope(scope)
            return True
        return False

    def delete_entry(self, scope: MemoryScope, entry_id: str) -> bool:
        if self.memories[scope].delete_entry(entry_id):
            self._save_scope(scope)
            return True
        return False

    def search(self, query: str, scope: MemoryScope | None = None) -> list[MemoryEntry]:
        results = [e for s in ([scope] if scope else list(MemoryScope)) for e in self.memories[s].search(query)]
        results.sort(key=lambda e: e.usage_count, reverse=True)
        return results

    def get_relevant_context(self, max_entries: int = 20, max_tokens: int = 8000) -> str:
        parts, total_tokens, seen = [], 0, set()
        for scope in (MemoryScope.LOCAL, MemoryScope.PROJECT, MemoryScope.USER):
            if not (entries := self.memories[scope].entries):
                continue
            fitted: list[MemoryEntry] = []
            for entry in reversed(entries):
                key = entry.content.strip()
                if not key or key in seen:
                    continue
                formatted = MemoryFile(scope=scope, entries=list(reversed([*fitted, entry]))).format_as_markdown(
                    include_header=True, include_ids=True
                )
                if total_tokens + estimate_tokens(formatted) > max_tokens:
                    continue
                fitted.append(entry)
                if len(fitted) >= max_entries:
                    break
            if not fitted:
                continue
            ordered = list(reversed(fitted))
            seen.update(e.content.strip() for e in ordered)
            formatted = MemoryFile(scope=scope, entries=ordered).format_as_markdown(
                include_header=True, include_ids=True
            )
            parts.append(formatted)
            total_tokens += estimate_tokens(formatted)
        return "\n\n".join(parts)

    def get_stats(self) -> dict[str, Any]:
        return {
            s.value: {
                "entries": len(m.entries),
                "size_bytes": m.size_bytes,
                "categories": list({e.category for e in m.entries}),
            }
            for s, m in self.memories.items()
        }

    def format_stats(self) -> str:
        lines = ["Memory System Status", "=" * 40, ""]
        for name, st in self.get_stats().items():
            lines.extend(
                [f"{name.title()} Memory:", f"  Entries: {st['entries']}", f"  Size: {st['size_bytes'] / 1024:.1f} KB"]
            )
            if st["categories"]:
                lines.append(f"  Categories: {', '.join(st['categories'][:5])}")
            lines.append("")
        return "\n".join(lines)


def create_memory_manager(workspace: str) -> MemoryManager:
    from pepsicode.context.memory_store import PostgresMemoryStore, postgres_requested

    if not postgres_requested():
        logger.info("Memory backend: file")
        return MemoryManager(workspace=workspace)
    try:
        store = PostgresMemoryStore(workspace)
        logger.info("Memory backend: PostgreSQL (%s)", store.describe())
        return MemoryManager(workspace=workspace, store=store)
    except Exception as error:  # noqa: BLE001
        logger.info("Memory backend: file (PostgreSQL unavailable: %s)", error)
        return MemoryManager(workspace=workspace)


def inject_memory_into_prompt(system_prompt: str, memory_manager: MemoryManager, max_tokens: int = 8000) -> str:
    memory_context = memory_manager.get_relevant_context(max_tokens=max_tokens)
    if not memory_context:
        return system_prompt
    return f"""{system_prompt}

## Project Memory & Context

The following information has been accumulated from previous sessions:

{memory_context}

Use this context to inform your decisions and follow established patterns."""
