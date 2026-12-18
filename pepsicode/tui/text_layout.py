"""Terminal cell measurement, ANSI-safe text layout and cached viewport dimensions."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from functools import lru_cache

from .theme import RESET

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_ts_cache: tuple[int, int] | None = None
_ts_cache_time: float = 0.0
_TS_TTL: float = 0.1
_WIDE_RANGES = (
    (0x1100, 0x115F),
    (0x2329, 0x232A),
    (0x2E80, 0x303E),
    (0x3040, 0xA4CF),
    (0xAC00, 0xD7A3),
    (0xF900, 0xFAFF),
    (0xFE10, 0xFE19),
    (0xFE30, 0xFE6F),
    (0xFF00, 0xFF60),
    (0xFFE0, 0xFFE6),
    (0x1F300, 0x1FAF6),
    (0x20000, 0x3FFFD),
)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def _cached_terminal_size() -> tuple[int, int]:
    global _ts_cache, _ts_cache_time
    now = time.monotonic()
    if _ts_cache is None or (now - _ts_cache_time) > _TS_TTL:
        try:
            ts = os.get_terminal_size()
            _ts_cache = (ts.columns, ts.lines) if ts.columns > 0 and ts.lines > 0 else (100, 40)
        except (AttributeError, ValueError, OSError):
            _ts_cache = (100, 40)
        _ts_cache_time = now
    return _ts_cache


def invalidate_terminal_size_cache() -> None:
    global _ts_cache
    _ts_cache = None


def char_display_width(char: str) -> int:
    if not char:
        return 0
    code = ord(char)
    if 0x20 <= code < 0x7F:
        return 1
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if any(lo <= code <= hi for lo, hi in _WIDE_RANGES) else 1


@lru_cache(maxsize=2048)
def _stripped_display_width(stripped: str) -> int:
    return len(stripped) if stripped.isascii() else sum(char_display_width(ch) for ch in stripped)


def string_display_width(text: str) -> int:
    stripped = strip_ansi(text) if "\x1b" in text else text
    return len(stripped) if stripped.isascii() else _stripped_display_width(stripped)


def _ansi_spans(text: str, pattern: re.Pattern[str]):
    start = 0
    if "\x1b" in text:
        for match in pattern.finditer(text):
            if start < match.start():
                yield None, start, match.start()
            yield match, match.start(), match.end()
            start = match.end()
    if start < len(text):
        yield None, start, len(text)


def truncate_plain(text: str, width: int) -> str:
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
            continue
        for idx in range(start, end):
            used += char_display_width(text[idx])
            if used > limit:
                parts.extend((text[start:idx], "...", *(t.group() for t in _ANSI_RE.finditer(text, end))))
                return "".join(parts)
        parts.append(text[start:end])
    return "".join(parts)


def wrap_text(text: str, width: int) -> str:
    if width <= 0:
        return text
    result_lines: list[str] = []
    for raw_line in text.split("\n"):
        raw_line = raw_line.expandtabs(4)
        if string_display_width(raw_line) <= width:
            result_lines.append(raw_line)
            continue
        cur: list[str] = []
        cur_w = 0
        sgr = ""

        def flush_line(active_sgr: str) -> None:
            nonlocal cur, cur_w
            result_lines.append("".join(cur) + ("\x1b[0m" if active_sgr else ""))
            cur, cur_w = ([active_sgr] if active_sgr else []), 0

        for match, start, end in _ansi_spans(raw_line, _ANSI_RE):
            seg = raw_line[start:end]
            if match:
                cur.append(seg)
                sgr = "" if seg in ("\x1b[0m", "\x1b[m") else sgr + seg
                continue
            first_word = True
            for word in seg.split(" "):
                if not word and not first_word:
                    if cur_w + 1 <= width:
                        cur.append(" ")
                        cur_w += 1
                    else:
                        flush_line(sgr)
                    continue
                word_w = _stripped_display_width(word) if word else 0
                space_w = 0 if first_word else 1
                if cur_w + space_w + word_w <= width:
                    if not first_word:
                        cur.append(" ")
                    if word:
                        cur.append(word)
                    cur_w += space_w + word_w
                    first_word = False
                    continue
                if cur_w > 0:
                    flush_line(sgr)
                else:
                    cur, cur_w = ([sgr] if sgr else []), 0
                for ch in word:
                    cw = char_display_width(ch)
                    if cur_w + cw > width and cur_w:
                        flush_line(sgr)
                    cur.append(ch)
                    cur_w += cw
                first_word = False
        if cur:
            flush_line(sgr)
    return "\n".join(result_lines)


def pad_plain(text: str, width: int) -> str:
    return text + " " * max(0, width - string_display_width(text))


def paint_row(text: str, width: int, background: str) -> str:
    if not background:
        return text
    painted = text.replace(RESET, RESET + background) if RESET else text
    return f"{background}{painted}{' ' * max(0, width - string_display_width(text))}{RESET}"


def truncate_path_middle(path: str, width: int) -> str:
    if string_display_width(path) <= width:
        return path
    if width <= 5:
        return truncate_plain(path, width)
    half = (width - 3) // 2
    start_chars, start_w = [], 0
    for c in path:
        if start_w + (cw := char_display_width(c)) > half:
            break
        start_chars.append(c)
        start_w += cw
    end_chars, end_w = [], 0
    for c in reversed(path):
        if end_w + (cw := char_display_width(c)) > width - 3 - start_w:
            break
        end_chars.append(c)
        end_w += cw
    return "".join(start_chars) + "..." + "".join(reversed(end_chars))


def wrap_panel_body_line(line: str, width: int) -> list[str]:
    inner_w = width - 4
    if string_display_width(line) <= inner_w:
        return [line]
    if inner_w > 0 and line.isascii() and line.isprintable() and " " not in line:
        return wrap_text(line, inner_w).split("\n")
    lines: list[str] = []
    cur, cur_w = "", 0
    for match, start, end in _ansi_spans(line, _ANSI_RE):
        if match:
            cur += line[start:end]
            continue
        for ch in line[start:end]:
            cw = char_display_width(ch)
            if cur_w + cw > inner_w:
                lines.append(cur)
                cur, cur_w = "", 0
                if ch == " ":
                    continue
            cur += ch
            cur_w += cw
    if cur:
        lines.append(cur)
    return lines
