from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from pepsicode.execution.filesystem import FILES
from pepsicode.intelligence.fallback import references, source_files
from pepsicode.intelligence.fallback import symbols as syntax_symbols
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop, req_str
from pepsicode.workspace import resolve_tool_path

_SYM_ICONS = {"class": "[C]", "function": "[F]", "variable": "[V]"}


def _validate_find_symbols(input_data: dict) -> dict:
    return {
        "path": input_data.get("path", "."),
        "symbol_type": enum_opt(input_data, "symbol_type", ("all", "class", "function", "variable"), "all"),
    }


def _run_find_symbols(input_data: dict, context) -> ToolResult:
    search_path = resolve_tool_path(context, input_data["path"], "read")
    symbol_type = input_data["symbol_type"]
    if not search_path.exists():
        return ToolResult(ok=False, output=f"Path not found: {search_path}")
    all_symbols: list[dict[str, Any]] = []
    for py_file in source_files(search_path):
        resolve_tool_path(context, str(py_file), "read")
        for sym in syntax_symbols(py_file):
            sym["file"] = str(py_file)
            if symbol_type == "all" or sym["type"] == symbol_type:
                all_symbols.append(sym)
    if not all_symbols:
        return ToolResult(ok=True, output=f"No symbols found in {input_data['path']}")
    by_file: dict[str, list[dict[str, Any]]] = {}
    for sym in all_symbols:
        by_file.setdefault(sym["file"], []).append(sym)
    lines = [
        f"Found {len(all_symbols)} symbol(s) in {input_data['path']} (Python AST / lexical declarations; use code_intelligence for LSP):",
        "",
    ]
    for file, symbols in by_file.items():
        lines.append(f"\U0001f4c4 {file}")
        for sym in symbols:
            extra_items = sym["args"] if sym["type"] == "function" else sym["bases"] if sym["type"] == "class" else ()
            extra = f"({', '.join(extra_items)})" if extra_items else ""
            lines.append(
                f"  {_SYM_ICONS.get(sym['type'], '[?]')} [{sym['type'][:3].upper()}] {sym['name']}{extra} (line {sym['line']})"
            )
            if sym["docstring"]:
                lines.append(f"      💬 {sym['docstring']}")
        lines.append("")
    return ToolResult(ok=True, output="\n".join(lines))


def _validate_find_references(input_data: dict) -> dict:
    return {"symbol_name": req_str(input_data, "symbol_name", strip=True), "path": input_data.get("path", ".")}


def _run_find_references(input_data: dict, context) -> ToolResult:
    symbol_name = input_data["symbol_name"]
    search_path = resolve_tool_path(context, input_data["path"], "read")
    if not search_path.exists():
        return ToolResult(ok=False, output=f"Path not found: {search_path}")
    all_refs: list[dict[str, Any]] = []
    for py_file in source_files(search_path):
        resolve_tool_path(context, str(py_file), "read")
        if py_file.exists():
            try:
                all_refs.extend(references(py_file, symbol_name))
            except (OSError, UnicodeDecodeError):
                pass
    if not all_refs:
        return ToolResult(ok=True, output=f"No references found for '{symbol_name}' in {input_data['path']}")
    by_file: dict[str, list[dict[str, Any]]] = {}
    for ref in all_refs:
        by_file.setdefault(str(Path(ref["file"])), []).append(ref)
    lines = [
        f"Found {len(all_refs)} lexical reference candidate(s) for '{symbol_name}' (not scope-resolved; use code_intelligence for LSP):",
        "",
    ]
    for file, refs in by_file.items():
        lines.append(f"\U0001f4c4 {file} ({len(refs)} refs)")
        lines.extend(f"  L{ref['line']}: {ref['code']}" for ref in refs[:20])
        if len(refs) > 20:
            lines.append(f"  ... and {len(refs) - 20} more")
        lines.append("")
    return ToolResult(ok=True, output="\n".join(lines))


def _validate_get_ast_info(input_data: dict) -> dict:
    return {"file_path": req_str(input_data, "file_path")}


def _run_get_ast_info(input_data: dict, context) -> ToolResult:
    target = resolve_tool_path(context, input_data["file_path"], "read")
    if not target.exists():
        return ToolResult(ok=False, output=f"File not found: {target}")
    try:
        content = FILES.read_text(target)
        tree = ast.parse(content, filename=str(target))
    except SyntaxError as e:
        return ToolResult(ok=False, output=f"Syntax error: {e}")
    except UnicodeDecodeError as e:
        return ToolResult(ok=False, output=f"Encoding error: {e}")
    nodes = list(ast.walk(tree))
    classes = sum(isinstance(n, ast.ClassDef) for n in nodes)
    functions = sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in nodes)
    imports = sum(isinstance(n, (ast.Import, ast.ImportFrom)) for n in nodes)
    import_list = [
        f"import {a.name}" if isinstance(n, ast.Import) else f"from {n.module or ''} import {a.name}"
        for n in nodes
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in n.names
    ]
    lines = [
        f"AST Info for {input_data['file_path']}",
        "=" * 50,
        "",
        f"Lines: {len(content.splitlines())}",
        f"Classes: {classes}",
        f"Functions: {functions}",
        f"Imports: {imports}",
        "",
        "Imports:",
        *(f"  {imp}" for imp in import_list[:20]),
        *([f"  ... and {len(import_list) - 20} more"] if len(import_list) > 20 else []),
    ]
    return ToolResult(ok=True, output="\n".join(lines))


find_symbols_tool = ToolDefinition(
    name="find_symbols",
    description="Find Python AST symbols and multi-language lexical declarations in source files. Use code_intelligence for language-server-backed navigation.",
    input_schema=obj_schema(
        {
            "path": prop("string", "File or directory path to search (default: current directory)"),
            "symbol_type": prop(
                "string", "Filter by symbol type (default: all)", enum=["all", "class", "function", "variable"]
            ),
        }
    ),
    validator=_validate_find_symbols,
    run=_run_find_symbols,
    concurrency_safe=True,
)

find_references_tool = ToolDefinition(
    name="find_references",
    description="Find exact identifier tokens across source files, excluding comments and strings. Results are lexical candidates; use code_intelligence for scope-resolved references and rename_symbol for renaming.",
    input_schema=obj_schema(
        {
            "symbol_name": prop("string", "Name of the symbol to find references for"),
            "path": prop("string", "File or directory path to search (default: current directory)"),
        },
        ["symbol_name"],
    ),
    validator=_validate_find_references,
    run=_run_find_references,
    concurrency_safe=True,
)

get_ast_info_tool = ToolDefinition(
    name="get_ast_info",
    description="Get AST information for a Python file including structure, imports, and statistics. Use this to understand file organization.",
    input_schema=obj_schema({"file_path": prop("string", "Path to Python file")}, ["file_path"]),
    validator=_validate_get_ast_info,
    run=_run_get_ast_info,
    concurrency_safe=True,
)
