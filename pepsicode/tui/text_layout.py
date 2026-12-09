"""Terminal cell measurement, ANSI-safe text layout and cached viewport dimensions."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from functools import lru_cache

from .theme import RESET

_ANSI_RE = re.compile(r"\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """Strip ANSI escape codes from text."""
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


_ts_cache: tuple[int, int] | None = None


_ts_cache_time: float = 0.0


_TS_TTL: float = 0.1


def _cached_terminal_size() -> tuple[int, int]:
    """Return (columns, rows) with caching."""
    global _ts_cache, _ts_cache_time
    now = time.monotonic()
    if _ts_cache is None or (now - _ts_cache_time) > _TS_TTL:
        try:
            ts = os.get_terminal_size()
            cols, rows = ts.columns, ts.lines
            if cols <= 0 or rows <= 0:
                _ts_cache = (100, 40)
            else:
                _ts_cache = (cols, rows)
        except (AttributeError, ValueError, OSError):
            _ts_cache = (100, 40)
        _ts_cache_time = now
    return _ts_cache


def invalidate_terminal_size_cache() -> None:
    """Force the next ``_cached_terminal_size`` call to re-query the OS."""
    global _ts_cache
    _ts_cache = None


def char_display_width(char: str) -> int:
    """CJK/Emoji width detection (return 2 for wide chars, 1 otherwise)."""
    if not char:
        return 0
    code = ord(char)
    if 0x20 <= code < 0x7F:
        return 1
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    if (
        0x1100 <= code <= 0x115F
        or code == 0x2329
        or code == 0x232A
        or (0x2E80 <= code <= 0xA4CF and code != 0x303F)
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE10 <= code <= 0xFE19
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
        or 0x1F300 <= code <= 0x1FAF6
        or 0x20000 <= code <= 0x3FFFD
    ):
        return 2
    return 1


@lru_cache(maxsize=2048)
def _stripped_display_width(stripped: str) -> int:
    """Width of a string that is already ANSI-stripped. Cached for hot paths."""
    if stripped.isascii():
        return len(stripped)
    return sum(char_display_width(char) for char in stripped)


def string_display_width(text: str) -> int:
    """Sum of char_display_width for stripped text. Uses LRU cache on stripped content."""
    if "\x1b" not in text:
        return len(text) if text.isascii() else _stripped_display_width(text)
    stripped = strip_ansi(text)
    # Control characters retain their legacy single-cell width, too.
    return len(stripped) if stripped.isascii() else _stripped_display_width(stripped)


def truncate_plain(text: str, width: int) -> str:
    """Truncate with '...' suffix, CJK aware. Preserves ANSI codes."""
    width = max(0, width)
    if string_display_width(text) <= width:
        return text

    if width <= 3:
        return "." * width

    limit = width - 3
    if text.isascii() and "\x1b" not in text:
        return text[:limit] + "..."

    parts: list[str] = []
    used = 0
    for match, start, end in _ansi_spans(text, _ANSI_RE):
        if match:
            parts.append(match.group())
        else:
            for index in range(start, end):
                char = text[index]
                used += char_display_width(char)
                if used > limit:
                    parts.extend((text[start:index], "..."))
                    parts.extend(tail.group() for tail in _ANSI_RE.finditer(text, end))
                    return "".join(parts)
            else:
                parts.append(text[start:end])
    return "".join(parts)


def _ansi_spans(text: str, pattern: re.Pattern[str]):
    """Yield visible chunks and escape codes."""
    start = 0
    if "\x1b" in text:
        for match in pattern.finditer(text):
            if start < match.start():
                yield None, start, match.start()
            yield match, match.start(), match.end()
            start = match.end()
    if start < len(text):
        yield None, start, len(text)


def wrap_text(text: str, width: int) -> str:
    """Wrap text to fit within ``width`` display columns.

    Unlike ``truncate_plain`` this never discards content -- lines that exceed
    the width are word-wrapped (breaking at spaces when possible) and
    character-wrapped when a single word is wider than the available space.

    * ANSI escape sequences are preserved and do not count toward width.
    * CJK / double-width characters are accounted for.
    """
    if width <= 0:
        return text

    result_lines: list[str] = []

    for raw_line in text.split("\n"):
        # Tabs must occupy explicit cells before measuring/wrapping output.
        raw_line = raw_line.expandtabs(4)
        if string_display_width(raw_line) <= width:
            result_lines.append(raw_line)
            continue

        current_line: list[str] = []
        current_width = 0
        active_sgr = ""

        for match, start, end in _ansi_spans(raw_line, _ANSI_RE):
            seg = raw_line[start:end]
            if match:
                current_line.append(seg)
                active_sgr = "" if seg in ("\x1b[0m", "\x1b[m") else active_sgr + seg
                continue

            # Split the visible segment on spaces to get word boundaries.
            words = seg.split(" ")
            first_word = True
            for word in words:
                if not word and not first_word:
                    # Preserve trailing / inter-word spaces.
                    space_w = 1
                    if current_width + space_w <= width:
                        current_line.append(" ")
                        current_width += space_w
                    else:
                        result_lines.append("".join(current_line) + ("\x1b[0m" if active_sgr else ""))
                        current_line = [active_sgr] if active_sgr else []
                        current_width = 0
                    continue

                word_w = _stripped_display_width(word) if word else 0
                space_w = 0 if first_word else 1

                # Does the word (with its leading space) fit on the current line?
                if current_width + space_w + word_w <= width:
                    if not first_word:
                        current_line.append(" ")
                        current_width += space_w
                    if word:
                        current_line.append(word)
                    current_width += word_w
                    first_word = False
                    continue

                # Word doesn't fit -- start a new line.
                if current_width > 0:
                    result_lines.append("".join(current_line) + ("\x1b[0m" if active_sgr else ""))
                current_line = [active_sgr] if active_sgr else []
                current_width = 0
                # Paths, identifiers and CJK text may have no word boundaries.
                for char in word:
                    char_width = char_display_width(char)
                    if current_width + char_width > width and current_width:
                        result_lines.append("".join(current_line) + ("\x1b[0m" if active_sgr else ""))
                        current_line = [active_sgr] if active_sgr else []
                        current_width = 0
                    current_line.append(char)
                    current_width += char_width
                first_word = False

        if current_line:
            result_lines.append("".join(current_line) + ("\x1b[0m" if active_sgr else ""))

    return "\n".join(result_lines)


def pad_plain(text: str, width: int) -> str:
    """Right-pad to width, CJK aware."""
    display_w = string_display_width(text)
    return text + (" " * max(0, width - display_w))


def paint_row(text: str, width: int, background: str) -> str:
    """Fill a row with a background color without losing the text's own styles."""
    if not background:
        return text
    # Re-arm the fill after every reset so styled spans keep their own colors.
    painted = text.replace(RESET, RESET + background) if RESET else text
    padding = " " * max(0, width - string_display_width(text))
    return f"{background}{painted}{padding}{RESET}"


def truncate_path_middle(path: str, width: int) -> str:
    """Truncate middle with '...' keeping both ends."""
    if string_display_width(path) <= width:
        return path
    if width <= 5:
        return truncate_plain(path, width)

    half = (width - 3) // 2
    start_chars = ""
    start_w = 0
    for c in path:
        cw = char_display_width(c)
        if start_w + cw > half:
            break
        start_chars += c
        start_w += cw

    end_chars: list[str] = []
    end_w = 0
    for c in reversed(path):
        cw = char_display_width(c)
        if end_w + cw > (width - 3 - start_w):
            break
        end_chars.append(c)
        end_w += cw

    return start_chars + "..." + "".join(reversed(end_chars))


def wrap_panel_body_line(line: str, width: int) -> list[str]:
    """Wrap inside a legacy panel while retaining its column and spacing rules."""
    inner_width = width - 4
    if string_display_width(line) <= inner_width:
        return [line]
    if inner_width > 0 and line.isascii() and line.isprintable() and " " not in line:
        return wrap_text(line, inner_width).split("\n")

    # Panels hard-wrap through word boundaries, skip the space at a break,
    # and leave inline styles open across rows.
    lines: list[str] = []
    current_line = ""
    current_width = 0
    for match, start, end in _ansi_spans(line, _ANSI_RE):
        if match:
            current_line += line[start:end]
            continue
        for char in line[start:end]:
            char_width = char_display_width(char)
            if current_width + char_width > inner_width:
                lines.append(current_line)
                current_line = ""
                current_width = 0
                if char == " ":
                    continue
            current_line += char
            current_width += char_width
    if current_line:
        lines.append(current_line)
    return lines
