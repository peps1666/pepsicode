from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, int_range, obj_schema, prop, req_str

_ACTIONS = ("explore", "schema", "query")


def _connect_to_db(conn_string: str, cwd: str) -> tuple[Any, str | None]:
    if m := re.match(r"sqlite://(/)(.+)|sqlite://(.+)", conn_string):
        db_path = Path(m.group(2)) if m.group(1) else Path(cwd) / m.group(3)
        from pepsicode.execution.runtime import current_scope
        from pepsicode.tooling import ToolContext
        from pepsicode.workspace import resolve_tool_path

        scope = current_scope()
        db_path = resolve_tool_path(
            ToolContext(cwd, permissions=scope.permissions if scope else None, execution=scope), str(db_path), "read"
        )
        if not db_path.exists():
            return None, f"Database file not found: {db_path}"
        try:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            return conn, None
        except Exception as e:
            return None, f"Connection failed: {e}"
    return None, "Unsupported database type: unknown"


def _table_meta(conn: Any, table_name: str) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    cols = [
        {"cid": r[0], "name": r[1], "type": r[2], "notnull": bool(r[3]), "default": r[4], "pk": bool(r[5])}
        for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    ]
    count = int(conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0])
    idxs = [
        {"seq": r[0], "name": r[1], "unique": bool(r[2])}
        for r in conn.execute(f"PRAGMA index_list({table_name})").fetchall()
    ]
    return cols, count, idxs


def _format_columns_and_indexes(cols: list[dict[str, Any]], idxs: list[dict[str, Any]], indent: str) -> list[str]:
    lines: list[str] = []
    if cols:
        lines.append(f"{indent}Columns:")
        for c in cols:
            pk = " 🔑" if c["pk"] else ""
            nullable = "" if c["notnull"] else " (nullable)"
            default = f" = {c['default']}" if c["default"] is not None else ""
            lines.append(f"{indent}  {c['name']}: {c['type']}{pk}{nullable}{default}")
    if idxs:
        lines.extend(["", f"{indent}Indexes:"])
        lines.extend(f"{indent}  {'UNIQUE ' if idx['unique'] else ''}{idx['name']}" for idx in idxs)
    return lines


def _validate(input_data: dict) -> dict:
    connection = req_str(input_data, "connection")
    action = enum_opt(input_data, "action", ("explore", "query", "schema"), "explore")
    query = input_data.get("query")
    if action == "query" and (not isinstance(query, str) or not query.strip()):
        raise ValueError("query is required when action is 'query'")
    return {
        "connection": connection,
        "action": action,
        "query": query,
        "table": input_data.get("table"),
        "limit": int_range(input_data, "limit", 1, 1000, 100),
    }


def _run(input_data: dict, context) -> ToolResult:
    action, query, table, limit = (
        input_data["action"],
        input_data.get("query"),
        input_data.get("table"),
        input_data["limit"],
    )
    conn, error = _connect_to_db(input_data["connection"], context.cwd)
    if error:
        return ToolResult(ok=False, output=f"鉂?{error}")
    try:
        tables = [
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        ]
        if action == "explore":
            if not tables:
                return ToolResult(ok=True, output="📭 Database exists but contains no tables.")
            lines = ["\U0001f4ca Database Schema", "=" * 60, "", f"Tables: {len(tables)}", ""]
            for name in tables:
                cols, count, idxs = _table_meta(conn, name)
                lines.extend(
                    [
                        f"\U0001f4c1 {name}",
                        f"  Rows: {count}",
                        "",
                        *_format_columns_and_indexes(cols, idxs, "  "),
                        "",
                        "-" * 60,
                        "",
                    ]
                )
            return ToolResult(ok=True, output="\n".join(lines))
        if action == "schema":
            if not table:
                return ToolResult(ok=False, output="鉂?'table' parameter is required when action is 'schema'")
            if table not in tables:
                return ToolResult(
                    ok=False, output=f"鉂?Table '{table}' not found. Available tables: {', '.join(tables)}"
                )
            cols, count, idxs = _table_meta(conn, table)
            lines = [f"\U0001f4c1 Table Schema: {table}", "=" * 60, "", f"Rows: {count}", ""]
            if not cols:
                lines.append("Columns:")
            lines.extend(_format_columns_and_indexes(cols, idxs, ""))
            return ToolResult(ok=True, output="\n".join(lines))
        if action == "query":
            if not query:
                return ToolResult(ok=False, output="鉂?'query' parameter is required when action is 'query'")
            if not query.strip().upper().startswith("SELECT"):
                return ToolResult(ok=False, output="鉂?Only SELECT queries are allowed for safety.")
            if "LIMIT" not in query.upper():
                query = f"{query.rstrip(';')} LIMIT {limit}"
            try:
                cursor = conn.execute(query)
                rows, columns = cursor.fetchall(), [d[0] for d in cursor.description]
            except Exception as e:
                return ToolResult(ok=False, output=f"鉂?Query failed: {e}\n\nQuery: {query}")
            lines = [
                "\U0001f4ca Query Results",
                "=" * 60,
                "",
                f"Rows returned: {len(rows)}",
                f"Columns: {', '.join(columns)}",
                "",
            ]
            if rows:
                row_dicts = [dict(r) for r in rows[:50]]
                widths = {c: min(max(len(c), *(len(str(r.get(c, ""))[:50]) for r in row_dicts)), 20) for c in columns}
                header = " | ".join(c.ljust(widths[c]) for c in columns)
                lines.extend([header, "-" * len(header)])
                lines.extend(" | ".join(str(r.get(c, ""))[:50].ljust(widths[c]) for c in columns) for r in row_dicts)
                if len(rows) > 50:
                    lines.append(f"\n... ({len(rows) - 50} more rows)")
            else:
                lines.append("(No rows returned)")
            return ToolResult(ok=True, output="\n".join(lines))
        return ToolResult(ok=False, output=f"Unknown action: {action}")
    finally:
        conn.close()


db_explorer_tool = ToolDefinition(
    name="db_explorer",
    description="Explore SQLite database structure and run read-only queries. Supports exploring all tables, viewing schemas, and executing SELECT queries with result formatting.",
    input_schema=obj_schema(
        {
            "connection": prop("string", "Database connection string (e.g., 'sqlite:///app.db' or 'sqlite://app.db')"),
            "action": prop("string", "Action to perform (default: explore)", enum=list(_ACTIONS)),
            "query": prop("string", "SQL SELECT query (required when action is 'query')"),
            "table": prop("string", "Table name (required when action is 'schema')"),
            "limit": prop("number", "Maximum rows to return (default: 100, max: 1000)"),
        },
        ["connection"],
    ),
    validator=_validate,
    run=_run,
)
