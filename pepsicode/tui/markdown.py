from __future__ import annotations

import re
from functools import lru_cache

from . import theme as _t
from .chrome import pad_plain, paint_row, string_display_width, strip_ansi, truncate_plain, wrap_text

_RE_TABLE_CELL_SEP = re.compile(r"^:?-+:?$")
_RE_LIST_ITEM = re.compile(r"^(\s*)[-*]\s+")
_RE_NUMBERED_LIST = re.compile(r"^(\s*)\d+\.\s+")
_RE_FILENAME = re.compile(r"^[^\s/\\]+\.[A-Za-z0-9_-]{1,16}$")
_RE_INLINE_COMBINED = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*|(?<!\*)\*([^*]+)\*(?!\*)")

_LANG_ALIASES = {
    alias: family
    for family, aliases in (
        ("python", ("py", "python", "python3")),
        ("js", ("js", "jsx", "ts", "tsx", "javascript", "typescript")),
        ("shell", ("sh", "bash", "zsh", "shell", "ps1", "powershell")),
        ("json", ("json",)),
        ("config", ("yaml", "yml", "toml", "ini")),
        ("c_like", ("go", "rust", "rs", "java", "c", "cpp", "c++", "cs")),
        ("sql", ("sql",)),
        ("diff", ("diff", "patch")),
    )
    for alias in aliases
}
_TOKEN_COLORS = {
    "comment": _t.SUBTLE,
    "str": _t.GREEN,
    "num": _t.YELLOW,
    "decorator": _t.YELLOW,
    "defkw": _t.CYAN,
    "kw": _t.MAGENTA,
}
_HEADING_SPECS = (
    ("### ", f"{_t.BRIGHT_WHITE}{_t.BOLD}", "  ", ""),
    ("## ", f"{_t.HEADING_ACCENT}{_t.BOLD}", "", ""),
    ("# ", f"{_t.HEADING_ACCENT}{_t.BOLD}", "", "▍ "),
)


def _inline_replace(m: re.Match) -> str:
    if (code := m.group(1)) is not None:
        path_like = "/" in code or "\\" in code or bool(_RE_FILENAME.fullmatch(code))
        return f"{_t.GREEN if path_like else _t.CODE_FG}{code}{_t.RESET}"
    if (bold := m.group(2)) is not None:
        return f"{_t.BOLD}{bold}{_t.RESET}"
    if (italic := m.group(3)) is not None:
        return f"{_t.ITALIC}{italic}{_t.RESET}"
    return str(m.group(0))


@lru_cache(maxsize=4096)
def _inline(text: str, resume: str = "") -> str:
    if not resume:
        return _RE_INLINE_COMBINED.sub(_inline_replace, text)
    return _RE_INLINE_COMBINED.sub(lambda m: _inline_replace(m) + resume, text)


def _table_cells(line: str) -> list[str] | None:
    line = line.strip()
    cells, cur, escaped, code, separators = [], [], False, False, 0
    for ch in line:
        if escaped:
            if ch != "|":
                cur.append("\\")
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "`":
            code = not code
            cur.append(ch)
        elif ch == "|" and not code:
            cells.append("".join(cur).strip())
            cur, separators = [], separators + 1
        else:
            cur.append(ch)
    if escaped:
        cur.append("\\")
    cells.append("".join(cur).strip())
    if not separators:
        return None
    if line.startswith("|"):
        cells.pop(0)
    if line.endswith("|") and not line.endswith("\\|"):
        cells.pop()
    return cells


def _is_table_separator(cells: list[str] | None, count: int) -> bool:
    return bool(cells and len(cells) == count and all(_RE_TABLE_CELL_SEP.fullmatch(cell) for cell in cells))


def _table_separator(widths: list[int]) -> str:
    n = len(widths)
    segs = ["─" * (max(1, w) + (1 if i in (0, n - 1) else 2)) for i, w in enumerate(widths)]
    return f"{_t.BORDER}{'┼'.join(segs)}{_t.RESET}"


def _render_table(header: list[str], rows: list[list[str]], width: int | None) -> list[str]:
    style = f"{_t.BRIGHT_WHITE}{_t.BOLD}"
    if not rows:
        return [f" {_t.BORDER}│{_t.RESET} ".join(f"{style}{_inline(cell, style)}{_t.RESET}" for cell in header)]
    header_parts = [
        [(m.start(), m.end(), _inline_replace(m)) for m in _RE_INLINE_COMBINED.finditer(cell)] for cell in header
    ]

    def render_hcell(cell: str, matches: list[tuple[int, int, str]], resume: str) -> str:
        parts, start = [], 0
        for left, right, rendered in matches:
            parts.extend((cell[start:left], rendered, resume))
            start = right
        return "".join([*parts, cell[start:]])

    wide_header = [f"{style}{render_hcell(c, m, style)}{_t.RESET}" for c, m in zip(header, header_parts, strict=True)]
    rendered_rows = [[_inline(cell) for cell in row] for row in rows]
    all_rows = [wide_header, *rendered_rows]
    measured = [[string_display_width(cell) for cell in row] for row in all_rows]
    widths = [0] * max(map(len, all_rows))
    for row in measured:
        for i, w in enumerate(row):
            widths[i] = max(widths[i], w)
    if width is None or sum(widths) + 3 * (len(widths) - 1) <= width:
        result = [
            f" {_t.BORDER}│{_t.RESET} ".join(
                cell + " " * (widths[i] - cw[i]) if i < len(row) - 1 else cell for i, cell in enumerate(row)
            )
            for row, cw in zip(all_rows, measured, strict=True)
        ]
        result.insert(1, _table_separator(widths))
        return result
    labels = [render_hcell(c, m, _t.BOLD) for c, m in zip(header, header_parts, strict=True)]
    result = []
    for row_idx, row in enumerate(rendered_rows):
        if row_idx:
            result.append("")
        for i, value in enumerate(row):
            label = labels[i] if i < len(labels) else ""
            result.append(f"{_t.BOLD}{label}{_t.RESET}: {value}" if label else value)
    return result


def _normalize_lang(lang: str) -> str:
    token = lang.strip().lower().split()[0] if lang and lang.strip() else ""
    return _LANG_ALIASES.get(token, "generic")


def _compile_lang_pattern(
    keywords: str,
    def_keywords: str = "",
    *,
    comments: str = "",
    decorator: bool = False,
    case_insensitive: bool = False,
) -> re.Pattern[str]:
    parts = [f"(?P<comment>{comments})"] if comments else []
    parts.append(r'(?P<str>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`)')
    if decorator:
        parts.append(r"(?P<decorator>@[A-Za-z_][A-Za-z0-9_.]*)")
    if def_keywords:
        parts.append(rf"(?P<defkw>\b(?:{def_keywords})\b)")
    if keywords:
        parts.append(rf"(?P<kw>\b(?:{keywords})\b)")
    parts.append(r"(?P<num>\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?)\b)")
    return re.compile("|".join(parts), re.IGNORECASE if case_insensitive else 0)


_LANG_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": _compile_lang_pattern(
        "and|as|assert|await|break|case|continue|del|elif|else|except|False|finally|for|from|if|import|in|is|"
        "lambda|match|None|not|or|pass|raise|return|True|try|while|with|yield",
        "async|class|def",
        comments=r"#[^\n]*",
        decorator=True,
    ),
    "js": _compile_lang_pattern(
        "as|await|break|case|catch|const|continue|default|else|export|extends|false|finally|for|from|if|"
        "implements|import|in|let|new|null|of|return|switch|throw|true|try|typeof|undefined|var|while",
        "async|class|enum|function|interface|type",
        comments=r"//[^\n]*",
        decorator=True,
    ),
    "shell": _compile_lang_pattern(
        "case|do|done|elif|else|esac|exit|export|fi|for|if|in|local|return|then|while", "function", comments=r"#[^\n]*"
    ),
    "c_like": _compile_lang_pattern(
        "async|await|break|case|catch|const|continue|else|false|for|if|impl|import|in|let|match|mut|new|null|"
        "package|pub|return|switch|true|try|use|var|while",
        "class|enum|fn|func|interface|struct|trait|type",
        comments=r"//[^\n]*",
    ),
    "sql": _compile_lang_pattern(
        "AND|AS|BY|CREATE|DELETE|DROP|FROM|GROUP|HAVING|IN|INNER|INSERT|INTO|IS|JOIN|LEFT|LIMIT|NOT|NULL|ON|OR|"
        "ORDER|SELECT|SET|TABLE|UPDATE|VALUES|WHERE",
        comments=r"--[^\n]*",
        case_insensitive=True,
    ),
    "generic": _compile_lang_pattern(
        "class|const|def|else|false|False|for|from|function|if|import|let|none|None|null|return|true|True|var|while",
        comments=r"#[^\n]*|//[^\n]*",
    ),
}
_JSON_TOKEN_RE = re.compile(
    r'(?P<key>"(?:\\.|[^"\\])*")(?=\s*:)|(?P<str>"(?:\\.|[^"\\])*")'
    r"|(?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|(?P<kw>\b(?:true|false|null)\b)"
)
_CONFIG_TOKEN_RE = re.compile(
    r'(?P<comment>#[^\n]*)|(?P<str>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
    r"|(?P<key>^[ \t]*[A-Za-z0-9_.-]+(?=\s*[:=]))|(?P<kw>\b(?:true|false|null|yes|no)\b)|(?P<num>\b\d+(?:\.\d+)?\b)"
)


@lru_cache(maxsize=4096)
def _highlight_code_line(line: str, lang: str) -> str:
    if not _t.CODE_FG or not line:
        return line
    family = _normalize_lang(lang)
    if family == "diff":
        if line.startswith(("+++", "---", "@@")):
            return f"{_t.CYAN}{line}{_t.RESET}"
        if line.startswith("+"):
            return f"{_t.GREEN}{line}{_t.RESET}"
        return f"{_t.RED}{line}{_t.RESET}" if line.startswith("-") else line
    pattern = (
        _JSON_TOKEN_RE
        if family == "json"
        else _CONFIG_TOKEN_RE
        if family == "config"
        else _LANG_PATTERNS.get(family, _LANG_PATTERNS["generic"])
    )

    def replace(match: re.Match[str]) -> str:
        group, token = match.lastgroup, match.group(0)
        if group == "key":
            stripped = token.lstrip(" \t")
            return f"{token[: len(token) - len(stripped)]}{_t.CODE_FG}{stripped}{_t.RESET}"
        return f"{color}{token}{_t.RESET}" if (color := _TOKEN_COLORS.get(group or "")) else token

    return pattern.sub(replace, line)


@lru_cache(maxsize=4096)
def _code_line_layout(raw: str, lang: str, block_w: int) -> tuple[str, ...]:
    raw, inner_w = raw.expandtabs(4), max(1, block_w - 2)
    highlighted = _highlight_code_line(raw, lang)
    wrapped = (
        [highlighted]
        if string_display_width(raw) <= inner_w and "\x1b" not in raw
        else wrap_text(highlighted, inner_w).split("\n")
    )
    return tuple(
        f"{_t.BORDER}│{_t.RESET}"
        f"{paint_row(f' {pad_plain(p, inner_w)} ', block_w, _t.CODE_BG) if _t.CODE_BG else f' {pad_plain(p, inner_w)} '}"
        f"{_t.BORDER}│{_t.RESET}"
        for p in wrapped
    )


def _render_code_block(code_lines: list[str], lang: str, width: int | None, *, closed: bool) -> list[str]:
    max_w = max((string_display_width(ln.expandtabs(4)) for ln in code_lines), default=0)
    lang_label = truncate_plain(lang, max(1, (width - 6) if width is not None else 32)) if lang else ""
    lang_need = string_display_width(lang_label) + 4
    desired = max(16, max_w + 2, lang_need)
    block_w = min(desired, max(3, width - 2)) if width is not None else desired
    top = (
        f"{_t.BORDER}╭─{_t.RESET}{_t.CYAN} {lang_label} {_t.RESET}{_t.BORDER}{'─' * max(1, block_w - lang_need + 1)}╮{_t.RESET}"
        if lang_label and block_w >= lang_need
        else f"{_t.BORDER}╭{'─' * block_w}╮{_t.RESET}"
    )
    rendered = [top, *(row for raw in code_lines for row in _code_line_layout(raw, lang, block_w))]
    if closed:
        rendered.append(f"{_t.BORDER}╰{'─' * block_w}╯{_t.RESET}")
    return rendered


def render_markdownish(input_text: str, width: int | None = None) -> str:
    lines, result, skip_until = input_text.split("\n"), [], 0
    for idx, line in enumerate(lines):
        if idx < skip_until:
            continue
        stripped = line.lstrip()
        if stripped.startswith("```"):
            fence_len = len(stripped) - len(stripped.lstrip("`"))
            info = stripped[fence_len:]
            if "`" not in info:
                cursor, closed = idx + 1, False
                while cursor < len(lines):
                    cand = lines[cursor].strip()
                    if cand.startswith("`" * fence_len) and not cand.strip("`"):
                        closed, cursor = True, cursor + 1
                        break
                    cursor += 1
                result.extend(
                    _render_code_block(
                        lines[idx + 1 : cursor - (1 if closed else 0)], info.strip(), width, closed=closed
                    )
                )
                skip_until = cursor
                continue
        if line.strip() in ("---", "***", "___"):
            rule_w = min(36, max(12, width - 4)) if width is not None else 24
            result.append(f"{_t.BORDER_DIM}{'─' * rule_w}{_t.RESET}")
            continue
        header = _table_cells(line) if "|" in line else None
        delim = _table_cells(lines[idx + 1]) if header and idx + 1 < len(lines) else None
        if header and _is_table_separator(delim, len(header)):
            rows: list[list[str]] = []
            skip_until = idx + 2
            while skip_until < len(lines) and (cells := _table_cells(lines[skip_until])) is not None:
                if len(cells) < len(header):
                    cells.extend([""] * (len(header) - len(cells)))
                rows.append(cells)
                skip_until += 1
            result.extend(_render_table(header, rows, width))
            continue
        if matched := next((spec for spec in _HEADING_SPECS if line.startswith(spec[0])), None):
            prefix, style, lead, bar = matched
            if result and strip_ansi(result[-1]).strip():
                result.append("")
            result.append(f"{lead}{style}{bar}{_inline(line[len(prefix) :], style)}{_t.RESET}")
            continue
        if line.startswith("> "):
            style = f"{_t.ITALIC}{_t.SUBTLE}"
            result.append(f"{_t.QUOTE_BAR}▎{_t.RESET} {style}{_inline(line[2:], style)}{_t.RESET}")
            continue
        if m := _RE_LIST_ITEM.match(line):
            formatted = f"{m.group(1)}{_t.HEADING_ACCENT}•{_t.RESET} {line[m.end() :]}"
        elif m2 := _RE_NUMBERED_LIST.match(line):
            indent = m2.group(1)
            formatted = (
                f"{indent}{_t.BRAND_LIME_DIM}{line[len(indent) : m2.end()].strip()}{_t.RESET} {line[m2.end() :]}"
            )
        else:
            formatted = line
        result.append(_inline(formatted))
    return "\n".join(result)
