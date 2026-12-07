"""Cross-platform raw terminal input and console mode restoration."""

from __future__ import annotations

import logging
import sys
from typing import Any

# Windows msvcrt scan-code -> ANSI escape sequence mapping.
# msvcrt.getwch() returns a two-char sequence for special keys:
#   prefix ('\x00' or '\xe0') + scan-code byte.
# We translate these to the ANSI sequences that input_parser.py already
# understands.
_WIN_SCANCODE_TO_ANSI: dict[int, str] = {
    72: "\x1b[A",  # Up
    80: "\x1b[B",  # Down
    77: "\x1b[C",  # Right
    75: "\x1b[D",  # Left
    71: "\x1b[H",  # Home
    79: "\x1b[F",  # End
    73: "\x1b[5~",  # Page Up
    81: "\x1b[6~",  # Page Down
    83: "\x1b[3~",  # Delete
    82: "\x1b[2~",  # Insert
    # Alt+Arrow (returned with \x00 prefix on some terminals)
    152: "\x1b[1;3A",  # Alt+Up
    160: "\x1b[1;3B",  # Alt+Down
    157: "\x1b[1;3C",  # Alt+Right
    155: "\x1b[1;3D",  # Alt+Left
    # Ctrl+Arrow
    141: "\x1b[1;5A",  # Ctrl+Up
    145: "\x1b[1;5B",  # Ctrl+Down
    116: "\x1b[1;5C",  # Ctrl+Right
    115: "\x1b[1;5D",  # Ctrl+Left
    146: "\x1b[2;5~",  # Ctrl+Insert
}


def _win_read_one_key() -> str:
    """Read one logical key from Windows msvcrt, translating special keys
    into ANSI escape sequences.

    Returns an empty string if no key is available.
    """
    import msvcrt

    if not msvcrt.kbhit():
        return ""

    ch = msvcrt.getwch()

    # Special-key prefix: next char is a scan code
    if ch in ("\x00", "\xe0"):
        if msvcrt.kbhit():
            scan = ord(msvcrt.getwch())
        else:
            # Prefix arrived alone (rare) -- treat as Escape
            return "\x1b"
        return _WIN_SCANCODE_TO_ANSI.get(scan, "")

    # Ctrl+C -> keep as '\x03' so parse_input_chunk handles it
    return ch


def _read_raw_char() -> str:
    """Read a single character from stdin in raw mode, cross-platform."""
    from pepsicode.tui import app

    if sys.platform == "win32":
        return app._win_read_one_key()
    else:
        import select

        fd = sys.stdin.fileno()
        ready, _, _ = select.select([fd], [], [], 0.05)
        if ready:
            # Use os.read() to bypass Python's TextIOWrapper buffering.
            # In raw/cbreak mode the kernel returns whatever bytes are
            # available, so os.read() won't block.
            data = app.os.read(fd, 4096)
            return data.decode("utf-8", errors="replace") if data else ""
        return ""


def _read_raw_chunk() -> str:
    """Read all available raw chars as a single chunk."""
    from pepsicode.tui import app

    if sys.platform == "win32":
        result = ""
        while True:
            ch = app._win_read_one_key()
            if not ch:
                break
            result += ch
        return result
    else:
        import select

        fd = sys.stdin.fileno()
        # First wait with a timeout for initial data
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return ""
        # Read all available bytes in one go.  In raw mode the kernel
        # delivers whatever has arrived so far; os.read() returns
        # immediately with 1..N bytes.
        data = app.os.read(fd, 4096)
        if not data:
            return ""
        # Drain any remaining bytes without blocking
        while True:
            ready2, _, _ = select.select([fd], [], [], 0)
            if not ready2:
                break
            more = app.os.read(fd, 4096)
            if not more:
                break
            data += more
        return data.decode("utf-8", errors="replace")


class _RawModeContext:
    """Context manager for raw terminal mode.

    On Unix: switches stdin to raw mode via termios/tty and restores on exit.
    On Windows: msvcrt provides character-at-a-time input natively, but we
    need to ensure the console code page is set for UTF-8 and VT processing
    is enabled.
    """

    def __init__(self) -> None:
        self._old_settings: Any = None
        self._old_cp: int | None = None
        self._old_input_mode: int | None = None
        self._input_handle: Any = None

    def __enter__(self) -> _RawModeContext:
        if sys.platform == "win32":
            # Ensure VT processing is active (idempotent)
            from pepsicode.tui.screen import _enable_windows_vt_processing

            _enable_windows_vt_processing()
            # Switch console to UTF-8 code page for proper Unicode handling
            try:
                import ctypes
                import ctypes.wintypes as wintypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                kernel32.GetStdHandle.restype = wintypes.HANDLE
                kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                self._input_handle = kernel32.GetStdHandle(-10)
                mode = wintypes.DWORD()
                if kernel32.GetConsoleMode(self._input_handle, ctypes.byref(mode)):
                    self._old_input_mode = mode.value
                    # Receive Ctrl+C as input, so selection handling runs before
                    # exit handling. QuickEdit must not intercept mouse drags.
                    raw_mode = (mode.value & ~(0x0001 | 0x0002 | 0x0004 | 0x0040)) | 0x0080
                    kernel32.SetConsoleMode(self._input_handle, raw_mode)
                self._old_cp = kernel32.GetConsoleOutputCP()
                kernel32.SetConsoleOutputCP(65001)  # UTF-8
            except (OSError, AttributeError, ImportError) as error:
                logging.getLogger("pepsicode.tui.app").debug(
                    "Windows console input setup failed (%s)", type(error).__name__
                )
        else:
            import termios

            fd = sys.stdin.fileno()
            self._old_settings = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            # Input flags: disable CR->NL translation and XON/XOFF flow control,
            # strip high bit, and break signal generation.
            new[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON)
            # Output flags: KEEP OPOST so that \n -> \r\n translation still
            # works.  tty.setraw() clears OPOST which causes "staircase"
            # output on Linux/macOS -- every newline only moves down without
            # returning the cursor to column 0.
            # new[1] is intentionally left untouched.
            # Control flags: set 8-bit chars
            new[2] &= ~(termios.CSIZE | termios.PARENB)
            new[2] |= termios.CS8
            # Local flags: disable echo, canonical mode, extended processing,
            # and signal generation from keys (Ctrl-C, Ctrl-Z).
            new[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
            # Special characters: read returns after 1 byte, no timeout.
            new[6][termios.VMIN] = 1
            new[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSAFLUSH, new)
        return self

    def __exit__(self, *_: Any) -> None:
        if sys.platform == "win32":
            if self._old_cp is not None or self._old_input_mode is not None:
                try:
                    import ctypes

                    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                    if self._old_input_mode is not None:
                        kernel32.SetConsoleMode(self._input_handle, self._old_input_mode)
                    if self._old_cp is not None:
                        kernel32.SetConsoleOutputCP(self._old_cp)
                except (OSError, AttributeError, ImportError) as error:
                    logging.getLogger("pepsicode.tui.app").debug(
                        "Windows console input restoration failed (%s)", type(error).__name__
                    )
        elif self._old_settings is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)
