from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop

_SKIP_DIRS = (".git", "__pycache__", "venv", "env", ".tox", "node_modules")


def _check_unused_imports(tree: ast.AST, content: str) -> list[dict[str, Any]]:
    imports = {
        alias.asname or alias.name: getattr(node, "lineno", 0)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    code_lines = [ln for ln in content.split("\n") if not ln.strip().startswith(("import ", "from "))]
    return [
        {
            "type": "unused_import",
            "severity": "warning",
            "message": f"Import '{name}' is imported but never used",
            "line": lineno,
        }
        for name, lineno in imports.items()
        if not any(name in ln for ln in code_lines)
    ]


def _check_hardcoded_values(tree: ast.AST) -> list[dict[str, Any]]:
    return [
        {
            "type": "magic_number",
            "severity": "info",
            "message": f"Consider extracting magic number '{node.value}' to a named constant",
            "line": getattr(node, "lineno", 0),
        }
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and node.value not in (0, 1, -1, 0.0, 1.0, -1.0)
    ][:10]


def _check_empty_docstrings(tree: ast.AST) -> list[dict[str, Any]]:
    return [
        {
            "type": "missing_docstring",
            "severity": "info",
            "message": f"{'Function' if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else 'Class'} '{getattr(n, 'name', 'unknown')}' has no docstring",
            "line": getattr(n, "lineno", 0),
        }
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not ast.get_docstring(n)
    ][:10]


def _check_long_functions(tree: ast.AST) -> list[dict[str, Any]]:
    return [
        {
            "type": "long_function",
            "severity": "warning",
            "message": f"Function '{n.name}' is {n.end_lineno - n.lineno} lines long (consider splitting)",
            "line": n.lineno,
        }
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.end_lineno is not None
        and n.end_lineno - n.lineno > 50
    ]


def _validate(input_data: dict) -> dict:
    return {
        "path": input_data.get("path", "."),
        "checks": enum_opt(input_data, "checks", ("all", "imports", "style", "complexity"), "all"),
    }


def _run(input_data: dict, context) -> ToolResult:
    target = FILES.checked_path(Path(context.cwd) / input_data["path"])
    checks_type = input_data["checks"]
    if not target.exists():
        return ToolResult(ok=False, output=f"Path not found: {target}")
    if target.is_file():
        py_files = [target]
    else:
        py_files = []
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            py_files.extend(Path(root) / f for f in files if f.endswith(".py"))
    all_issues: list[dict[str, Any]] = []
    files_reviewed = 0
    for py_file in py_files:
        try:
            content = FILES.read_text(py_file)
            tree = ast.parse(content, filename=str(py_file))
        except (SyntaxError, UnicodeDecodeError):
            continue
        files_reviewed += 1
        rel = str(py_file.relative_to(context.cwd))
        found: list[dict[str, Any]] = []
        if checks_type in ("all", "imports"):
            found.extend(_check_unused_imports(tree, content))
        if checks_type in ("all", "style"):
            found.extend(_check_hardcoded_values(tree))
            found.extend(_check_empty_docstrings(tree))
        if checks_type in ("all", "complexity"):
            found.extend(_check_long_functions(tree))
        all_issues.extend({**issue, "file": rel} for issue in found)
    severity_order = {"error": 0, "warning": 1, "info": 2}
    all_issues.sort(key=lambda x: severity_order.get(x["severity"], 3))
    lines = [
        "Code Review Result",
        "=" * 60,
        "",
        f"Files reviewed: {files_reviewed}",
        f"Issues found: {len(all_issues)}",
        "",
    ]
    errors = [i for i in all_issues if i["severity"] == "error"]
    for sev, label in (("error", "❌ Errors"), ("warning", "⚠️  Warnings"), ("info", "ℹ️  Info")):
        group = [i for i in all_issues if i["severity"] == sev]
        if group:
            lines.append(f"{label} ({len(group)}):")
            for issue in group[:10]:
                lines.extend([f"  L{issue.get('line', '?')} {issue['file']}", f"     {issue['message']}"])
            lines.append("")
    if not all_issues:
        lines.append("✓ No issues found! Code looks clean.")
    return ToolResult(ok=len(errors) == 0, output="\n".join(lines))


code_review_tool = ToolDefinition(
    name="code_review",
    description="Review Python code quality by checking for unused imports, hardcoded values, missing docstrings, and long functions. Use this after making changes to ensure code quality.",
    input_schema=obj_schema(
        {
            "path": prop("string", "File or directory path to review (default: current directory)"),
            "checks": prop(
                "string", "Types of checks to run (default: all)", enum=["all", "imports", "style", "complexity"]
            ),
        }
    ),
    validator=_validate,
    run=_run,
)
