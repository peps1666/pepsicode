"""Read-only navigation and explicitly approved multi-file semantic rename."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pepsicode.core.file_review import build_unified_diff
from pepsicode.execution.filesystem import FILES
from pepsicode.execution.filesystem import version as file_version
from pepsicode.intelligence import fallback
from pepsicode.intelligence.lsp import LanguageServers, LspUnavailableError, document_key, offset
from pepsicode.tooling import ToolCapability, ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str
from pepsicode.workspace import resolve_tool_path


def _replace_file(path: Path, content: bytes, *, expected=None) -> None:
    FILES.write(FILES.context(path), path, content, expected=expected)


def _validate(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("file_path is required")
    req_str(value, "file_path")
    action = value.get("action", "symbols")
    if action not in {"symbols", "definition", "references", "diagnostics", "rename"}:
        raise ValueError("Choose symbols, definition, references, diagnostics or rename")
    for key in ("line", "column"):
        n = value.get(key, 1)
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError(f"{key} must be a positive 1-based integer")
    if action == "rename":
        name = value.get("new_name")
        if not isinstance(name, str) or not name.strip() or any(c in name for c in "\0\r\n"):
            raise ValueError("new_name must be a non-empty, single-line name; the language server validates syntax")
    return {**value, "action": action, "line": value.get("line", 1), "column": value.get("column", 1)}


def _apply_rename(edit: dict, manager: LanguageServers, context, client=None) -> dict:
    if not isinstance(edit, dict):
        raise ValueError("Language server did not return a workspace edit")
    changes = dict(edit.get("changes", {}))
    clients = [client] if client is not None else list(manager.clients.values())
    for doc_change in edit.get("documentChanges", []):
        if not isinstance(doc_change, dict) or "textDocument" not in doc_change:
            raise ValueError("File creation, deletion and moves are not supported by rename_symbol")
        doc = doc_change["textDocument"]
        uri, ver = doc["uri"], doc.get("version")
        if uri in changes:
            raise ValueError("Duplicate edits for the same document")
        if ver is not None and not any(
            (item := s._documents.get(document_key(uri))) and item[1] == ver for s in clients
        ):
            raise ValueError("Rename edit targets an unknown or stale document version")
        changes[uri] = doc_change["edits"]
    planned: list[tuple[Path, bytes, bytes]] = []
    for uri, edits in changes.items():
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise ValueError("Rename edits must target local file URIs")
        path = resolve_tool_path(context, url2pathname(parsed.path), "write")
        prev = FILES.snapshot(context, path, for_edit=True).content
        if prev is None:
            raise FileNotFoundError(str(path))
        text = prev.decode("utf-8")
        if any((d := s._documents.get(document_key(uri))) is not None and d[0] != text for s in clients):
            raise ValueError(f"File changed since language-server analysis: {path}")
        if any(existing == path for existing, _, _ in planned):
            raise ValueError("Multiple URIs target the same file")
        spans = sorted(
            ((offset(text, i["range"]["start"]), offset(text, i["range"]["end"]), i["newText"]) for i in edits),
            key=lambda s: (s[0], s[1]),
        )
        last_end = -1
        for start, end, repl in spans:
            if start < last_end or end < start or not isinstance(repl, str):
                raise ValueError("Overlapping or invalid rename edits")
            last_end = end
        updated = text
        for start, end, repl in reversed(spans):
            updated = updated[:start] + repl + updated[end:]
        if context.permissions is not None:
            out = context.permissions.check_edit(str(path), build_unified_diff(str(path), text, updated))
            if out.is_denied or out.is_unavailable:
                raise PermissionError(out.denial_message(scope=str(path)))
        planned.append((path, prev, updated.encode("utf-8")))
    for path, prev, _ in planned:
        if FILES.read_bytes(path) != prev:
            raise ValueError(f"File changed during rename approval: {path}")
    if context.cancellation_event is not None and context.cancellation_event.is_set():
        raise RuntimeError("Rename cancelled before writing")
    written = []
    try:
        for path, prev, upd in planned:
            if FILES.read_bytes(path) != prev:
                raise ValueError(f"File changed while applying rename: {path}")
            _replace_file(path, upd, expected=file_version(prev))
            written.append((path, prev, upd))
    except (OSError, ValueError):
        for path, prev, upd in reversed(written):
            if FILES.read_bytes(path) == upd:
                _replace_file(path, prev, expected=file_version(upd))
        raise
    return {"changed_files": [str(path) for path, _, _ in planned]}


def create_code_intelligence_tools(manager: LanguageServers) -> list[ToolDefinition]:
    def navigate(value, context):
        path, action = resolve_tool_path(context, value["file_path"], "read"), value["action"]
        try:
            res = manager.client(path, context).query(
                action, path, value["line"], value["column"], context, value.get("new_name", "")
            )
            return ToolResult(
                True,
                json.dumps(
                    {"backend": "lsp", "action": action, "result_positions": "zero_based_utf16", "result": res},
                    ensure_ascii=False,
                ),
            )
        except (LspUnavailableError, OSError) as error:
            if action == "rename":
                return ToolResult(False, f"Semantic rename requires a working language server: {error}")
            if action == "diagnostics":
                res: object = {"status": "not_available", "reason": str(error)}
            elif action == "symbols":
                res = fallback.symbols(path)
            else:
                lines = FILES.read_text(path).splitlines()
                if not 1 <= value["line"] <= len(lines):
                    raise ValueError("line is outside the document") from None
                match = next(
                    (
                        m
                        for m in re.finditer(r"[A-Za-z_$][\w$]*", lines[value["line"] - 1])
                        if m.start() <= value["column"] - 1 < m.end()
                    ),
                    None,
                )
                if match is None:
                    raise ValueError("Place the cursor on a symbol") from None
                name, res = match.group(), []
                for f in fallback.source_files(Path(context.cwd)):
                    f = resolve_tool_path(context, str(f), "read")
                    try:
                        found = fallback.symbols(f) if action == "definition" else fallback.references(f, name)
                        res.extend(
                            {"file": str(f), **item} for item in found if action != "definition" or item["name"] == name
                        )
                    except (OSError, UnicodeError):
                        continue
                    if len(res) >= 200:
                        break
                res = res[:200]
            return ToolResult(
                True,
                json.dumps(
                    {
                        "backend": "fallback",
                        "warning": f"{error}; lexical candidates are not resolved semantic references",
                        "action": action,
                        "result": res,
                    },
                    ensure_ascii=False,
                ),
            )

    def rename(value, context):
        path = resolve_tool_path(context, value["file_path"], "read")
        client = manager.client(path, context)
        edit = client.query("rename", path, value["line"], value["column"], context, value["new_name"])
        return ToolResult(True, json.dumps(_apply_rename(edit, manager, context, client), ensure_ascii=False))

    props = {
        "file_path": prop("string"),
        "line": prop("integer", minimum=1),
        "column": prop("integer", minimum=1),
        "action": prop("string", enum=["symbols", "definition", "references", "diagnostics", "rename"]),
        "new_name": prop("string"),
    }
    return [
        ToolDefinition(
            "code_intelligence",
            "Use a language server for symbols, go-to-definition, references and diagnostics. Positions are 1-based Unicode columns. rename returns a read-only edit preview; use rename_symbol to apply it. Falls back to explicitly labelled syntax/lexical candidates when a server is not installed.",
            obj_schema(props, ["file_path"]),
            _validate,
            navigate,
            capabilities={ToolCapability.READ_ONLY},
        ),
        ToolDefinition(
            "rename_symbol",
            "Semantically rename a symbol and its references across files using LSP, after path/edit approvals. Requires a working language server; never performs textual substitution as fallback.",
            obj_schema({k: v for k, v in props.items() if k != "action"}, ["file_path", "line", "column", "new_name"]),
            lambda value: _validate({**value, "action": "rename"}),
            rename,
        ),
    ]
