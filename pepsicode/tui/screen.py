from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass

from .chrome import _ansi_spans, char_display_width, strip_ansi, truncate_plain

BEGIN_SYNCHRONIZED_UPDATE = "\x1b[?2026h"
END_SYNCHRONIZED_UPDATE = "\x1b[?2026l"
REVERSE_ON = "\x1b[7m"
REVERSE_OFF = "\x1b[27m"
_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ENTER_ALT_SCREEN = "\u001b[?1049h"
EXIT_ALT_SCREEN = "\u001b[?1049l"
ERASE_SCREEN_AND_HOME = "\u001b[2J\u001b[H"
ENABLE_MOUSE_TRACKING = "\u001b[?1000h\u001b[?1002h\u001b[?1006h"
DISABLE_MOUSE_TRACKING = "\u001b[?1006l\u001b[?1002l\u001b[?1000l"
SAVE_DISABLE_ALTERNATE_SCROLL = "\u001b[?1007s\u001b[?1007l"
RESTORE_ALTERNATE_SCROLL = "\u001b[?1007r"
_DUMB_TERMS = frozenset({"dumb", "linux", ""})
_vt_enabled = False
_original_input_mode: int | None = None


@dataclass
class Selection:
    anchor: tuple[int, int]
    focus: tuple[int, int]

    def ordered(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return (self.anchor, self.focus) if self.anchor <= self.focus else (self.focus, self.anchor)

    @property
    def is_empty(self) -> bool:
        return self.anchor == self.focus

    def columns_for_row(self, row: int) -> tuple[int, int] | None:
        (start_row, start_col), (end_row, end_col) = self.ordered()
        if row < start_row or row > end_row:
            return None
        return (start_col if row == start_row else 0), (end_col + 1 if row == end_row else 1 << 30)

    def extract_text(self, lines: list[str], *, max_col: int | None = None) -> str:
        if self.is_empty or not lines:
            return ""
        (start_row, _), (end_row, _) = self.ordered()
        picked = []
        for row in range(max(0, start_row), min(end_row, len(lines) - 1) + 1):
            if (span := self.columns_for_row(row)) is not None:
                end = min(span[1], max_col) if max_col and max_col > 0 else span[1]
                picked.append(slice_columns(strip_ansi(lines[row]), span[0], end).rstrip())
        return "\n".join(picked).strip("\n")


def highlight_columns(line: str, start: int, end: int) -> str:
    out: list[str] = []
    col = 0
    inside = False
    for match, offset, stop in _ansi_spans(line, _CSI_RE):
        if match:
            out.append(match.group())
            if inside:
                out.append(REVERSE_ON)
            continue
        for ch in line[offset:stop]:
            w = char_display_width(ch)
            if not inside and start <= col < end and w:
                out.append(REVERSE_ON)
                inside = True
            elif inside and col >= end:
                out.append(REVERSE_OFF)
                inside = False
            out.append(ch)
            col += w
    if inside:
        out.append(REVERSE_OFF)
    return "".join(out)


def slice_columns(text: str, start: int, end: int) -> str:
    out: list[str] = []
    col = 0
    for ch in text:
        if col >= end:
            break
        if start <= col:
            out.append(ch)
        col += char_display_width(ch)
    return "".join(out)


class FrameRenderer:
    def __init__(self) -> None:
        self._lines: list[str] = []
        self._source: list[str] = []
        self._content: list[str] = []
        self._size: tuple[int, int] | None = None
        self.selection: Selection | None = None
        self.row_highlights: dict[int, tuple[int, int]] | None = None

    def draw(self, lines: list[str], cols: int, rows: int) -> None:
        cols, rows = max(2, cols), max(1, rows)
        source = lines[:rows]
        same_size = self._size == (cols, rows)
        content = [
            self._content[i]
            if same_size and i < len(self._source) and ln == self._source[i]
            else truncate_plain(ln, cols - 1)
            for i, ln in enumerate(source)
        ] + [""] * (rows - len(source))
        frame = list(content)
        if self.row_highlights is not None:
            for i, span in self.row_highlights.items():
                if 0 <= i < len(frame):
                    frame[i] = highlight_columns(frame[i], *span)
        elif self.selection is not None and not self.selection.is_empty:
            for i, ln in enumerate(frame):
                if (span := self.selection.columns_for_row(i)) is not None:
                    frame[i] = highlight_columns(ln, *span)
        previous = self._lines if same_size else []
        updates = [
            f"\x1b[{i + 1};1H\x1b[0m{ln}\x1b[0m\x1b[K"
            for i, ln in enumerate(frame)
            if not (i < len(previous) and previous[i] == ln)
        ]
        if updates:
            payload = BEGIN_SYNCHRONIZED_UPDATE + "".join(updates) + END_SYNCHRONIZED_UPDATE
            try:
                sys.stdout.write(payload)
            except UnicodeEncodeError:
                encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
                sys.stdout.write(payload.encode(encoding, errors="replace").decode(encoding, errors="replace"))
            sys.stdout.flush()
        self._lines, self._content, self._source, self._size = frame, content, source, (cols, rows)

    def selected_text(self) -> str:
        return self.selection.extract_text(self._content) if self.selection is not None else ""


def _enable_windows_vt_processing() -> None:
    global _vt_enabled, _original_input_mode
    if _vt_enabled:
        return
    if sys.platform != "win32":
        _vt_enabled = True
        return
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        for hid in (-11, -12):
            h, mode = kernel32.GetStdHandle(hid), wintypes.DWORD()
            if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                kernel32.SetConsoleMode(h, mode.value | 0x0005)
        h_in, mode_in = kernel32.GetStdHandle(-10), wintypes.DWORD()
        if kernel32.GetConsoleMode(h_in, ctypes.byref(mode_in)):
            _original_input_mode = mode_in.value
            kernel32.SetConsoleMode(h_in, mode_in.value | 0x0200)
    except Exception:
        pass
    _vt_enabled = True


def _restore_windows_console_mode() -> None:
    global _original_input_mode, _vt_enabled
    if _original_input_mode is None:
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-10), _original_input_mode)
        _original_input_mode, _vt_enabled = None, False
    except (OSError, AttributeError, ImportError) as error:
        logging.getLogger(__name__).debug("Windows console mode restoration failed (%s)", type(error).__name__)


def hide_cursor() -> None:
    _enable_windows_vt_processing()
    sys.stdout.write("\u001b[?25l")
    sys.stdout.flush()


def show_cursor() -> None:
    sys.stdout.write("\u001b[?25h")
    sys.stdout.flush()


def _is_dumb_terminal() -> bool:
    return sys.platform != "win32" and os.environ.get("TERM", "") in _DUMB_TERMS


def mouse_tracking_enabled() -> bool:
    return os.environ.get("PEPSI_CODE_MOUSE", "").strip().lower() not in {"0", "false", "no", "off"}


def enter_alternate_screen() -> None:
    _enable_windows_vt_processing()
    if _is_dumb_terminal():
        return
    mouse = ENABLE_MOUSE_TRACKING if mouse_tracking_enabled() else ""
    sys.stdout.write(
        DISABLE_MOUSE_TRACKING
        + SAVE_DISABLE_ALTERNATE_SCROLL
        + ENTER_ALT_SCREEN
        + ERASE_SCREEN_AND_HOME
        + mouse
        + "\x1b[?2004h"
    )
    sys.stdout.flush()


def exit_alternate_screen() -> None:
    if _is_dumb_terminal():
        return
    sys.stdout.write("\x1b[?2004l" + DISABLE_MOUSE_TRACKING + EXIT_ALT_SCREEN + RESTORE_ALTERNATE_SCROLL)
    sys.stdout.flush()
    _restore_windows_console_mode()


def clear_screen() -> None:
    sys.stdout.write("\u001b[2J\u001b[H")
    sys.stdout.flush()
