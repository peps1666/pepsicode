from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from pathlib import Path

from pepsicode.intelligence.lsp import LANGUAGES

SKIP_DIRS = {".git", "__pycache__", "node_modules", "dist", "build", ".venv", "venv", "env", ".tox", ".pepsi-code"}
_JS_TOKEN = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`|[A-Za-z_$][\w$]*"
)
_JS_DECL = re.compile(r"\b(class|interface|enum|type|function|const|let|var)\s+([A-Za-z_$][\w$]*)")


def source_files(root: Path):
    if root.is_file():
        yield root
        return
    count = 0
    for parent, directories, files in os.walk(root):
        directories[:] = sorted(d for d in directories if d not in SKIP_DIRS and not (Path(parent) / d).is_symlink())
        for name in sorted(files):
            path = Path(parent) / name
            if path.suffix in LANGUAGES and not path.is_symlink():
                yield path
                if (count := count + 1) >= 2000:
                    return


def references(path: Path, name: str) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    found: list[dict] = []
    if path.suffix in {".py", ".pyi"}:
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.NAME and tok.string == name:
                    found.append({"line": tok.start[0], "column": tok.start[1] + 1})
        except (tokenize.TokenError, IndentationError):
            pass
    else:
        for m in _JS_TOKEN.finditer(text):
            if m.group() == name:
                s = m.start()
                found.append({"line": text.count("\n", 0, s) + 1, "column": s - text.rfind("\n", 0, s)})
    lines = text.splitlines()
    return [
        {
            "file": str(path),
            **item,
            "code": lines[item["line"] - 1].strip()[:160],
            "backend": "lexical (not resolved references)",
        }
        for item in found
    ]


def symbols(path: Path) -> list[dict]:
    text, result, is_py = path.read_text(encoding="utf-8"), [], path.suffix in {".py", ".pyi"}
    if is_py:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                result.append(
                    {
                        "name": node.name,
                        "type": "class" if isinstance(node, ast.ClassDef) else "function",
                        "line": node.lineno,
                        "column": node.col_offset + 1,
                    }
                )
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        result.append(
                            {
                                "name": target.id,
                                "type": "variable",
                                "line": target.lineno,
                                "column": target.col_offset + 1,
                            }
                        )
    else:
        masked = list(text)
        for tok in _JS_TOKEN.finditer(text):
            if tok.group().startswith(("//", "/*", "'", '"', "`")):
                for idx in range(tok.start(), tok.end()):
                    if masked[idx] != "\n":
                        masked[idx] = " "
        for m in _JS_DECL.finditer("".join(masked)):
            kind, name = m.groups()
            idx = m.start(2)
            sym_type = (
                "function" if kind == "function" else "class" if kind in {"class", "interface", "enum"} else "variable"
            )
            result.append(
                {
                    "name": name,
                    "type": sym_type,
                    "line": text.count("\n", 0, idx) + 1,
                    "column": idx - text.rfind("\n", 0, idx),
                }
            )
    backend = "python-ast" if is_py else "lexical declarations"
    return [{**item, "args": [], "bases": [], "decorators": [], "docstring": "", "backend": backend} for item in result]
