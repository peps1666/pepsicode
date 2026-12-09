from __future__ import annotations

import re
from functools import lru_cache

from .chrome import pad_plain, paint_row, string_display_width, strip_ansi, truncate_plain, wrap_text
from .theme import (
    BOLD,
    BORDER,
    BORDER_DIM,
    BRAND_LIME_DIM,
    BRIGHT_WHITE,
    CODE_BG,
    CODE_FG,
    CYAN,
    GREEN,
    HEADING_ACCENT,
    ITALIC,
    MAGENTA,
    QUOTE_BAR,
    RED,
    RESET,
    SUBTLE,
    YELLOW,
)

# Pre-compiled regexes for markdown parsing
_RE_TABLE_CELL_SEP = re.compile(r"^:?-+:?$")
_RE_LIST_ITEM = re.compile(r"^(\s*)[-*]\s+")
_RE_NUMBERED_LIST = re.compile(r"^(\s*)\d+\.\s+")
_RE_FILENAME = re.compile(r"^[^\s/\\]+\.[A-Za-z0-9_-]{1,16}$")

# Combined inline pattern: match code, bold, or italic in a single pass
# Order matters: code first (most specific), then bold, then italic
_RE_INLINE_COMBINED = re.compile(
    r"`([^`]+)`"  # group 1: inline code
    r"|\*\*([^*]+)\*\*"  # group 2: bold
    r"|(?<!\*)\*([^*]+)\*(?!\*)"  # group 3: italic
)


def _inline_replace(m: re.Match) -> str:
    """Single-pass replacement callback for inline markdown."""
    if m.group(1) is not None:
        value = m.group(1)
        path_like = "/" in value or "\\" in value or bool(_RE_FILENAME.fullmatch(value))
        return f"{GREEN if path_like else CODE_FG}{value}{RESET}"
    if m.group(2) is not None:
        return f"{BOLD}{m.group(2)}{RESET}"
    if m.group(3) is not None:
        return f"{ITALIC}{m.group(3)}{RESET}"
    matched: str = m.group(0)
    return matched


@lru_cache(maxsize=4096)
def _inline(text: str, resume: str = "") -> str:
    if not resume:
        return _RE_INLINE_COMBINED.sub(_inline_replace, text)
    return _RE_INLINE_COMBINED.sub(lambda m: _inline_replace(m) + resume, text)


def _table_cells(line: str) -> list[str] | None:
    """Split Markdown cells without treating escaped or code-span pipes as borders."""
    line = line.strip()
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    code = False
    separators = 0
    for ch in line:
        if escaped:
            if ch != "|":
                current.append("\\")
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "`":
            code = not code
            current.append(ch)
        elif ch == "|" and not code:
            cells.append("".join(current).strip())
            current = []
            separators += 1
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    if not separators:
        return None
    if line.startswith("|"):
        cells.pop(0)
    if line.endswith("|") and not line.endswith("\\|"):
        cells.pop()
    return cells


def _is_table_separator(cells: list[str] | None, count: int) -> bool:
    return bool(cells and len(cells) == count and all(_RE_TABLE_CELL_SEP.fullmatch(cell) for cell in cells))


def _table_row(cells: list[str], *, header: bool = False, widths: list[int] | None = None) -> str:
    style = f"{BRIGHT_WHITE}{BOLD}" if header else ""
    rendered = []
    for index, cell in enumerate(cells):
        content = f"{style}{_inline(cell, style)}{RESET}" if header else _inline(cell)
        if widths and index < len(cells) - 1:
            content += " " * max(0, widths[index] - string_display_width(content))
        rendered.append(content)
    return f" {BORDER}│{RESET} ".join(rendered)


def _table_separator(widths: list[int]) -> str:
    segments = []
    for index, col_w in enumerate(widths):
        extra = 1 if index in (0, len(widths) - 1) else 2
        segments.append("─" * (max(1, col_w) + extra))
    return f"{BORDER}{'┼'.join(segments)}{RESET}"


def _render_table(header: list[str], rows: list[list[str]], width: int | None) -> list[str]:
    if not rows:
        return [_table_row(header, header=True)]
    style = f"{BRIGHT_WHITE}{BOLD}"
    # Record the inline matches once. Narrow labels restore bold only,
    # while the wide header restores both foreground and bold.
    header_parts = [
        ([(match.start(), match.end(), _inline_replace(match)) for match in _RE_INLINE_COMBINED.finditer(cell)])
        for cell in header
    ]

    def render_header_cell(cell: str, matches: list[tuple[int, int, str]], resume: str) -> str:
        parts = []
        start = 0
        for left, right, rendered in matches:
            parts.extend((cell[start:left], rendered, resume))
            start = right
        parts.append(cell[start:])
        return "".join(parts)

    wide_header = [
        f"{style}{render_header_cell(cell, matches, style)}{RESET}"
        for cell, matches in zip(header, header_parts, strict=True)
    ]
    rendered_rows = [[_inline(cell) for cell in row] for row in rows]
    all_rows = [wide_header, *rendered_rows]
    widths = [0] * max(map(len, all_rows))
    measured = [[string_display_width(cell) for cell in row] for row in all_rows]
    for row in measured:
        for index, cell_width in enumerate(row):
            widths[index] = max(widths[index], cell_width)

    total_width = sum(widths) + 3 * (len(widths) - 1)
    if width is None or total_width <= width:
        result = []
        for row, cell_widths in zip(all_rows, measured, strict=True):
            padded = [
                cell + " " * (widths[index] - cell_widths[index]) if index < len(row) - 1 else cell
                for index, cell in enumerate(row)
            ]
            result.append(f" {BORDER}│{RESET} ".join(padded))
        result.insert(1, _table_separator(widths))
        return result

    # Narrow screens use labeled fields, so wrapping cannot obscure which
    # value belongs to which column. An explicit empty value remains visible.
    labels = [render_header_cell(cell, matches, BOLD) for cell, matches in zip(header, header_parts, strict=True)]
    result = []
    for row_index, row in enumerate(rendered_rows):
        if row_index:
            result.append("")
        for index, value in enumerate(row):
            label = labels[index] if index < len(labels) else ""
            result.append(f"{BOLD}{label}{RESET}: {value}" if label else value)
    return result


_LANG_ALIASES = {
    "py": "python",
    "python": "python",
    "python3": "python",
    "js": "js",
    "jsx": "js",
    "ts": "js",
    "tsx": "js",
    "javascript": "js",
    "typescript": "js",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "shell": "shell",
    "ps1": "shell",
    "powershell": "shell",
    "json": "json",
    "yaml": "config",
    "yml": "config",
    "toml": "config",
    "ini": "config",
    "go": "c_like",
    "rust": "c_like",
    "rs": "c_like",
    "java": "c_like",
    "c": "c_like",
    "cpp": "c_like",
    "c++": "c_like",
    "cs": "c_like",
    "sql": "sql",
    "diff": "diff",
    "patch": "diff",
}


def _normalize_lang(lang: str) -> str:
    token = lang.strip().lower().split()[0] if lang and lang.strip() else ""
    return _LANG_ALIASES.get(token, "generic")


def _compile_lang_pattern(
    keywords: tuple[str, ...],
    def_keywords: tuple[str, ...] = (),
    *,
    hash_comment: bool = False,
    slash_comment: bool = False,
    sql_comment: bool = False,
    decorator: bool = False,
    case_insensitive: bool = False,
) -> re.Pattern[str]:
    parts: list[str] = []
    comments: list[str] = []
    if hash_comment:
        comments.append(r"#[^\n]*")
    if slash_comment:
        comments.append(r"//[^\n]*")
    if sql_comment:
        comments.append(r"--[^\n]*")
    if comments:
        parts.append(f"(?P<comment>{'|'.join(comments)})")
    parts.append(r'(?P<str>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`)')
    if decorator:
        parts.append(r"(?P<decorator>@[A-Za-z_][A-Za-z0-9_.]*)")
    if def_keywords:
        parts.append(r"(?P<defkw>\b(?:" + "|".join(re.escape(k) for k in def_keywords) + r")\b)")
    if keywords:
        parts.append(r"(?P<kw>\b(?:" + "|".join(re.escape(k) for k in keywords) + r")\b)")
    parts.append(r"(?P<num>\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?)\b)")
    flags = re.IGNORECASE if case_insensitive else 0
    return re.compile("|".join(parts), flags)


_LANG_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": _compile_lang_pattern(
        (
            "and",
            "as",
            "assert",
            "await",
            "break",
            "case",
            "continue",
            "del",
            "elif",
            "else",
            "except",
            "False",
            "finally",
            "for",
            "from",
            "if",
            "import",
            "in",
            "is",
            "lambda",
            "match",
            "None",
            "not",
            "or",
            "pass",
            "raise",
            "return",
            "True",
            "try",
            "while",
            "with",
            "yield",
        ),
        ("async", "class", "def"),
        hash_comment=True,
        decorator=True,
    ),
    "js": _compile_lang_pattern(
        (
            "as",
            "await",
            "break",
            "case",
            "catch",
            "const",
            "continue",
            "default",
            "else",
            "export",
            "extends",
            "false",
            "finally",
            "for",
            "from",
            "if",
            "implements",
            "import",
            "in",
            "let",
            "new",
            "null",
            "of",
            "return",
            "switch",
            "throw",
            "true",
            "try",
            "typeof",
            "undefined",
            "var",
            "while",
        ),
        ("async", "class", "enum", "function", "interface", "type"),
        slash_comment=True,
        decorator=True,
    ),
    "shell": _compile_lang_pattern(
        (
            "case",
            "do",
            "done",
            "elif",
            "else",
            "esac",
            "exit",
            "export",
            "fi",
            "for",
            "if",
            "in",
            "local",
            "return",
            "then",
            "while",
        ),
        ("function",),
        hash_comment=True,
    ),
    "c_like": _compile_lang_pattern(
        (
            "async",
            "await",
            "break",
            "case",
            "catch",
            "const",
            "continue",
            "else",
            "false",
            "for",
            "if",
            "impl",
            "import",
            "in",
            "let",
            "match",
            "mut",
            "new",
            "null",
            "package",
            "pub",
            "return",
            "switch",
            "true",
            "try",
            "use",
            "var",
            "while",
        ),
        ("class", "enum", "fn", "func", "interface", "struct", "trait", "type"),
        slash_comment=True,
    ),
    "sql": _compile_lang_pattern(
        (
            "AND",
            "AS",
            "BY",
            "CREATE",
            "DELETE",
            "DROP",
            "FROM",
            "GROUP",
            "HAVING",
            "IN",
            "INNER",
            "INSERT",
            "INTO",
            "IS",
            "JOIN",
            "LEFT",
            "LIMIT",
            "NOT",
            "NULL",
            "ON",
            "OR",
            "ORDER",
            "SELECT",
            "SET",
            "TABLE",
            "UPDATE",
            "VALUES",
            "WHERE",
        ),
        sql_comment=True,
        case_insensitive=True,
    ),
    "generic": _compile_lang_pattern(
        (
            "class",
            "const",
            "def",
            "else",
            "false",
            "False",
            "for",
            "from",
            "function",
            "if",
            "import",
            "let",
            "none",
            "None",
            "null",
            "return",
            "true",
            "True",
            "var",
            "while",
        ),
        hash_comment=True,
        slash_comment=True,
    ),
}

_JSON_TOKEN_RE = re.compile(
    r'(?P<key>"(?:\\.|[^"\\])*")(?=\s*:)'
    r'|(?P<str>"(?:\\.|[^"\\])*")'
    r"|(?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)"
    r"|(?P<kw>\b(?:true|false|null)\b)"
)

_CONFIG_TOKEN_RE = re.compile(
    r"(?P<comment>#[^\n]*)"
    r'|(?P<str>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
    r"|(?P<key>^[ \t]*[A-Za-z0-9_.-]+(?=\s*[:=]))"
    r"|(?P<kw>\b(?:true|false|null|yes|no)\b)"
    r"|(?P<num>\b\d+(?:\.\d+)?\b)"
)


@lru_cache(maxsize=4096)
def _highlight_code_line(line: str, lang: str) -> str:
    """Apply lightweight single-pass ANSI syntax coloring when terminal colors are enabled."""
    if not CODE_FG or not line:
        return line
    family = _normalize_lang(lang)
    if family == "diff":
        if line.startswith(("+++", "---", "@@")):
            return f"{CYAN}{line}{RESET}"
        if line.startswith("+"):
            return f"{GREEN}{line}{RESET}"
        if line.startswith("-"):
            return f"{RED}{line}{RESET}"
        return line

    if family == "json":
        pattern = _JSON_TOKEN_RE
    elif family == "config":
        pattern = _CONFIG_TOKEN_RE
    else:
        pattern = _LANG_PATTERNS.get(family, _LANG_PATTERNS["generic"])

    def replace(match: re.Match[str]) -> str:
        group = match.lastgroup
        token = match.group(0)
        if group == "comment":
            return f"{SUBTLE}{token}{RESET}"
        if group == "str":
            return f"{GREEN}{token}{RESET}"
        if group == "key":
            stripped = token.lstrip(" \t")
            indent = token[: len(token) - len(stripped)]
            return f"{indent}{CODE_FG}{stripped}{RESET}"
        if group in ("num", "decorator"):
            return f"{YELLOW}{token}{RESET}"
        if group == "defkw":
            return f"{CYAN}{token}{RESET}"
        if group == "kw":
            return f"{MAGENTA}{token}{RESET}"
        return token

    return pattern.sub(replace, line)


@lru_cache(maxsize=4096)
def _code_line_layout(raw: str, lang: str, block_w: int) -> tuple[str, ...]:
    """Reuse completed code rows while text is appended to the active line."""
    raw = raw.expandtabs(4)
    inner_text_w = max(1, block_w - 2)
    highlighted = _highlight_code_line(raw, lang)
    wrapped = (
        [highlighted]
        if string_display_width(raw) <= inner_text_w and "\x1b" not in raw
        else wrap_text(highlighted, inner_text_w).split("\n")
    )
    rendered = []
    for part in wrapped:
        body = paint_row(f" {pad_plain(part, inner_text_w)} ", block_w, CODE_BG) if CODE_BG else f" {part}"
        rendered.append(f"{BORDER}│{RESET}{body}")
    return tuple(rendered)


def _render_code_block(code_lines: list[str], lang: str, width: int | None, *, closed: bool) -> list[str]:
    """Render a fenced code block with a uniform background width and rounded borders."""
    max_line_w = max((string_display_width(line.expandtabs(4)) for line in code_lines), default=0)
    lang_label = truncate_plain(lang, max(1, (width - 6) if width is not None else 32)) if lang else ""
    lang_need = string_display_width(lang_label) + 4
    desired = max(16, max_line_w + 2, lang_need)
    block_w = min(desired, max(8, width - 2)) if width is not None else desired

    if lang_label and block_w >= lang_need:
        dash_count = max(1, block_w - lang_need + 1)
        top = f"{BORDER}╭─{RESET}{CYAN} {lang_label} {RESET}{BORDER}{'─' * dash_count}{RESET}"
    else:
        top = f"{BORDER}╭{'─' * block_w}{RESET}"

    rendered = [top]
    for raw in code_lines:
        rendered.extend(_code_line_layout(raw, lang, block_w))
    if closed:
        rendered.append(f"{BORDER}╰{'─' * block_w}{RESET}")
    return rendered


def render_markdownish(input_text: str, width: int | None = None) -> str:
    lines = input_text.split("\n")
    result_lines: list[str] = []

    def separate_section() -> None:
        """Give a heading its own row instead of gluing it to the text above."""
        if result_lines and strip_ansi(result_lines[-1]).strip():
            result_lines.append("")

    skip_until = 0
    for index, line in enumerate(lines):
        if index < skip_until:
            continue
        formatted = line

        if line.startswith("```"):
            lang = line[3:].strip()
            code_lines: list[str] = []
            cursor = index + 1
            closed = False
            while cursor < len(lines):
                if lines[cursor].startswith("```"):
                    closed = True
                    cursor += 1
                    break
                code_lines.append(lines[cursor])
                cursor += 1
            result_lines.extend(_render_code_block(code_lines, lang, width, closed=closed))
            skip_until = cursor
            continue

        trimmed_line = line.strip()

        # Horizontal rule
        if trimmed_line in ("---", "***", "___"):
            rule_w = min(36, max(12, width - 4)) if width is not None else 24
            result_lines.append(f"{BORDER_DIM}{'─' * rule_w}{RESET}")
            continue

        # Recognize tables only when a header is followed by a delimiter row.
        header = _table_cells(line) if "|" in line else None
        delimiter = _table_cells(lines[index + 1]) if header and index + 1 < len(lines) else None
        if header and _is_table_separator(delimiter, len(header)):
            rows: list[list[str]] = []
            skip_until = index + 2
            while skip_until < len(lines):
                cells = _table_cells(lines[skip_until])
                if cells is None:
                    break
                if len(cells) < len(header):
                    cells.extend([""] * (len(header) - len(cells)))
                rows.append(cells)
                skip_until += 1
            result_lines.extend(_render_table(header, rows, width))
            continue

        # Headings rely on color and weight for hierarchy: underlining the accent
        # color doubles the emphasis and reads like a link, so no decoration here.
        if line.startswith("### "):
            style = f"{BRIGHT_WHITE}{BOLD}"
            separate_section()
            result_lines.append(f"  {style}{_inline(line[4:], style)}{RESET}")
            continue
        if line.startswith("## "):
            style = f"{HEADING_ACCENT}{BOLD}"
            separate_section()
            result_lines.append(f"{style}{_inline(line[3:], style)}{RESET}")
            continue
        if line.startswith("# "):
            style = f"{HEADING_ACCENT}{BOLD}"
            separate_section()
            result_lines.append(f"{style}▍ {_inline(line[2:], style)}{RESET}")
            continue

        # Blockquote with visual bar
        if line.startswith("> "):
            style = f"{ITALIC}{SUBTLE}"
            result_lines.append(f"{QUOTE_BAR}▎{RESET} {style}{_inline(line[2:], style)}{RESET}")
            continue

        # Unordered list items with colored bullet
        m = _RE_LIST_ITEM.match(line)
        if m:
            indent = m.group(1)
            rest = line[m.end() :]
            formatted = f"{indent}{HEADING_ACCENT}•{RESET} {rest}"
        else:
            # Numbered list items with colored number
            m2 = _RE_NUMBERED_LIST.match(line)
            if m2:
                indent = m2.group(1)
                rest = line[m2.end() :]
                num = line[len(indent) : m2.end()].strip()
                formatted = f"{indent}{BRAND_LIME_DIM}{num}{RESET} {rest}"

        # Inline formatting — single-pass for code + bold + italic
        formatted = _inline(formatted)

        result_lines.append(formatted)

    return "\n".join(result_lines)
