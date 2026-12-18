"""Pluggable storage backends for the layered memory system."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Protocol

from pepsicode.execution.filesystem import FILES, version
from pepsicode.execution.runtime import current_tool_context

logger = logging.getLogger(__name__)
_PG_ENV_VARS = (
    "PEPSI_MEMORY_PG_DBNAME",
    "PEPSI_MEMORY_PG_USER",
    "PEPSI_MEMORY_PG_PASSWORD",
    "PEPSI_MEMORY_PG_HOST",
    "PEPSI_MEMORY_PG_PORT",
)


def _pg_setting(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def postgres_requested() -> bool:
    return os.environ.get("PEPSI_MEMORY_BACKEND", "").strip().lower() == "postgres" or any(
        os.environ.get(name) for name in _PG_ENV_VARS
    )


class MemoryStore(Protocol):
    def save_scope(self, scope: MemoryScope, entries: list[MemoryEntry]) -> None: ...
    def load_scope(self, scope: MemoryScope) -> list[MemoryEntry]: ...


from pepsicode.context.memory import MemoryEntry, MemoryFile, MemoryPaths, MemoryScope  # noqa: E402


class FileMemoryStore:
    def __init__(self, workspace: str, *, paths: MemoryPaths | None = None):
        self.workspace = workspace
        paths = paths if paths is not None else MemoryPaths.for_workspace(workspace)
        self.paths = {
            MemoryScope.USER: paths.user_memory,
            MemoryScope.PROJECT: paths.project_memory,
            MemoryScope.LOCAL: paths.local_memory,
        }
        self._versions: dict[Path, str] = {}

    def _get_scope_path(self, scope: MemoryScope) -> Path:
        return self.paths[scope]

    def load_scope(self, scope: MemoryScope) -> list[MemoryEntry]:
        path = self._get_scope_path(scope)
        memory_md, memory_json = path / "MEMORY.md", path / "memory.json"
        for target in (memory_json, memory_md):
            self._versions[target] = version(target.read_bytes() if target.exists() else None)
        if memory_json.exists():
            try:
                data = json.loads(memory_json.read_text(encoding="utf-8"))
                return [MemoryEntry.from_dict(d) for d in data.get("entries", [])]
            except (json.JSONDecodeError, KeyError):
                pass
        return self._parse_memory_md(memory_md.read_text(encoding="utf-8"), scope) if memory_md.exists() else []

    @staticmethod
    def _parse_memory_md(content: str, scope: MemoryScope) -> list[MemoryEntry]:
        category, counter, entries = "general", 0, []
        for raw in content.split("\n"):
            line = raw.strip()
            if not line or line.startswith(("#", "*")):
                if line.startswith("## "):
                    category = line[3:].strip().lower()
                continue
            if line.startswith("- "):
                body, tags = line[2:], []
                if "`" in body:
                    for m in re.findall(r"`([^`]+)`", body):
                        tags.extend(m.split())
                    body = re.sub(r"`[^`]+`", "", body).strip()
                counter += 1
                entries.append(
                    MemoryEntry(id=f"{scope.value}-{counter}", scope=scope, category=category, content=body, tags=tags)
                )
        return entries

    def save_scope(self, scope: MemoryScope, entries: list[MemoryEntry]) -> None:
        path = self._get_scope_path(scope)
        data = {"scope": scope.value, "last_updated": time.time(), "entries": [e.to_dict() for e in entries]}
        self._write(path / "memory.json", json.dumps(data, indent=2, ensure_ascii=False))
        self._write(path / "MEMORY.md", MemoryFile(scope=scope, entries=entries).format_as_markdown())

    def _write(self, path: Path, content: str):
        FILES.write_text(FILES.context(path), path, content, expected=self._versions.get(path))
        self._versions[path] = version(content.encode("utf-8"))


class PostgresMemoryStore:
    def __init__(self, workspace: str):
        self.workspace, self._conn = workspace, None
        self._connect()
        self._ensure_table()

    def describe(self) -> str:
        return f"{_pg_setting('PEPSI_MEMORY_PG_DBNAME', 'my_first_db')}@{_pg_setting('PEPSI_MEMORY_PG_HOST', 'localhost')}:{_pg_setting('PEPSI_MEMORY_PG_PORT', '5432')}"

    def _scope_workspace(self, scope: MemoryScope) -> str:
        return "" if scope is MemoryScope.USER else str(Path(self.workspace).resolve())

    def _connect(self) -> None:
        try:
            import psycopg2  # type: ignore[import-not-found]
        except ImportError as error:
            raise RuntimeError(f"psycopg2 not installed: {error}") from error
        password = _pg_setting("PEPSI_MEMORY_PG_PASSWORD")
        if not password:
            raise RuntimeError("PEPSI_MEMORY_PG_PASSWORD is not set")
        self._conn = psycopg2.connect(
            dbname=_pg_setting("PEPSI_MEMORY_PG_DBNAME", "my_first_db"),
            user=_pg_setting("PEPSI_MEMORY_PG_USER", "postgres"),
            password=password,
            host=_pg_setting("PEPSI_MEMORY_PG_HOST", "localhost"),
            port=_pg_setting("PEPSI_MEMORY_PG_PORT", "5432"),
        )
        self._conn.autocommit = False

    def _ensure_table(self) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """CREATE TABLE IF NOT EXISTS pepsi_memory (
                    workspace TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL, id TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general', content TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL DEFAULT 0, updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                    tags JSONB NOT NULL DEFAULT '[]'::jsonb, usage_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (workspace, scope, id))"""
            )
            cur.execute("ALTER TABLE pepsi_memory ADD COLUMN IF NOT EXISTS workspace TEXT NOT NULL DEFAULT ''")
            cur.execute(
                "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = 'pepsi_memory'::regclass AND i.indisprimary"
            )
            if "workspace" not in {row[0] for row in cur.fetchall()}:
                cur.execute("ALTER TABLE pepsi_memory DROP CONSTRAINT IF EXISTS pepsi_memory_pkey")
                cur.execute("ALTER TABLE pepsi_memory ADD PRIMARY KEY (workspace, scope, id)")
        self._conn.commit()

    def _rollback(self, label: str) -> None:
        try:
            self._conn.rollback()
        except Exception as error:
            logger.debug("Postgres memory %s rollback failed (%s)", label, type(error).__name__)

    def load_scope(self, scope: MemoryScope) -> list[MemoryEntry]:
        try:
            with self._conn.cursor() as cur:
                cur.execute(
                    "SELECT id, category, content, created_at, updated_at, tags, usage_count "
                    "FROM pepsi_memory WHERE scope = %s AND workspace = %s ORDER BY created_at",
                    (scope.value, self._scope_workspace(scope)),
                )
                rows = cur.fetchall()
            self._conn.commit()
        except Exception as error:  # noqa: BLE001
            logger.warning("PostgresMemoryStore.load_scope failed: %s", error)
            self._rollback("read")
            return []
        entries = []
        for row in rows:
            tags = row[5]
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            entries.append(
                MemoryEntry(
                    id=row[0],
                    scope=scope,
                    category=row[1] or "general",
                    content=row[2],
                    created_at=row[3] or time.time(),
                    updated_at=row[4] or time.time(),
                    tags=tags if isinstance(tags, list) else [],
                    usage_count=row[6] or 0,
                )
            )
        return entries

    def save_scope(self, scope: MemoryScope, entries: list[MemoryEntry]) -> None:
        workspace, context = self._scope_workspace(scope), current_tool_context()
        if context is not None:
            from pepsicode.execution.external import authorize

            authorize(context, "save memory scope", f"{self.describe()}/{workspace}/{scope.value}", mutating=True)
            context.effect_state = "unknown"
        try:
            with self._conn.cursor() as cur:
                cur.execute("DELETE FROM pepsi_memory WHERE scope = %s AND workspace = %s", (scope.value, workspace))
                for e in entries:
                    cur.execute(
                        "INSERT INTO pepsi_memory (workspace, scope, id, category, content, created_at, updated_at, tags, usage_count) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            workspace,
                            scope.value,
                            e.id,
                            e.category,
                            e.content,
                            e.created_at,
                            e.updated_at,
                            json.dumps(e.tags),
                            e.usage_count,
                        ),
                    )
            self._conn.commit()
            if context is not None:
                context.effect_state = "completed"
        except Exception as error:  # noqa: BLE001
            logger.warning("PostgresMemoryStore.save_scope failed: %s", error)
            self._rollback("write")
            if context is not None:
                raise

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception as error:
                logger.debug("Postgres memory connection cleanup failed (%s)", type(error).__name__)
            self._conn = None
