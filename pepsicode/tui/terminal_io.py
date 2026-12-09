"""Cross-platform terminal raw mode, wakeups and ready input reads."""

from __future__ import annotations

import math
import os
import struct
import sys
import threading
from typing import Any


class _TerminalWakeup:
    """Wait for native input readiness, background work or the next UI timer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pipe: tuple[int, int] | None = None
        self._event = threading.Event()
        self.resized = False
        self._console = None
        self._native_event = None
        self._native_timer = None
        self._kernel = None
        self._skip_console_once = False
        if sys.platform != "win32":
            self._pipe = os.pipe()
            for fd in self._pipe:
                os.set_blocking(fd, False)
            return

        import ctypes
        from ctypes import wintypes

        try:
            kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel.GetStdHandle.restype = wintypes.HANDLE
            kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateEventW.restype = wintypes.HANDLE
            kernel.WaitForMultipleObjects.argtypes = [
                wintypes.DWORD,
                ctypes.POINTER(wintypes.HANDLE),
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel.WaitForMultipleObjects.restype = wintypes.DWORD
            for function in (kernel.SetEvent, kernel.CloseHandle):
                function.argtypes = [wintypes.HANDLE]
            for function in (kernel.PeekConsoleInputW, kernel.ReadConsoleInputW):
                function.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            console = kernel.GetStdHandle(-10)
            if kernel.GetConsoleMode(console, ctypes.byref(wintypes.DWORD())):
                self._native_event = kernel.CreateEventW(None, False, False, None)
                if self._native_event:
                    self._console = console
                    self._kernel = kernel
                    self._native_timer = self._open_precise_timer()
        except (AttributeError, OSError, TypeError, ValueError):
            pass

    def _open_precise_timer(self) -> Any:
        """Use the high-resolution timer available on current Windows consoles."""
        import ctypes
        from ctypes import wintypes

        create_timer = getattr(self._kernel, "CreateWaitableTimerExW", None)
        if create_timer is None:
            return None
        create_timer.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        create_timer.restype = wintypes.HANDLE
        self._kernel.SetWaitableTimer.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_longlong),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
        ]
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION and TIMER_MODIFY_STATE | SYNCHRONIZE.
        return create_timer(None, None, 2, 0x100002)

    def notify(self) -> None:
        with self._lock:
            if self._pipe is not None:
                try:
                    os.write(self._pipe[1], b"\0")
                except BlockingIOError:
                    pass  # A full pipe is already readable.
            elif self._native_event is not None:
                self._kernel.SetEvent(self._native_event)
            else:
                self._event.set()

    def wait(self, timeout: float | None, *, active: bool) -> bool:
        """Return true when stdin can be read without blocking."""
        if self._pipe is not None:
            import select

            fd = sys.stdin.fileno()
            read_fd = self._pipe[0]
            ready, _, _ = select.select([fd, read_fd], [], [], timeout)
            if read_fd in ready:
                try:
                    os.read(read_fd, 4096)
                except BlockingIOError:
                    pass
            return fd in ready

        import msvcrt

        if msvcrt.kbhit():
            self._skip_console_once = False
            return True
        if self._native_event is not None:
            import ctypes
            from ctypes import wintypes

            # msvcrt ignores non-key records. A signalled console with no
            # readable key must yield to the timers instead of spinning.
            handles = [self._native_event]
            if self._skip_console_once:
                timeout = min(0.016, timeout) if timeout is not None else 0.016
            else:
                handles.append(self._console)
            console_index = 1 if len(handles) > 1 else None
            millis = 0xFFFFFFFF if timeout is None else math.ceil(timeout * 1000)
            if self._native_timer is not None and timeout is not None and timeout > 0:
                due = ctypes.c_longlong(-max(1, math.ceil(timeout * 10_000_000)))
                if self._kernel.SetWaitableTimer(self._native_timer, ctypes.byref(due), 0, None, None, False):
                    handles.append(self._native_timer)
                    millis = 0xFFFFFFFF
            array = (wintypes.HANDLE * len(handles))(*handles)
            result = self._kernel.WaitForMultipleObjects(len(handles), array, False, millis)
            if result != 0xFFFFFFFF:
                self._skip_console_once = False
                if result != console_index:
                    return False
                if msvcrt.kbhit():
                    return True
                self._skip_console_once = self._discard_console_notifications()
                return False
            with self._lock:
                self._kernel.CloseHandle(self._native_event)
                self._native_event = None

        # Redirected stdin and test consoles still get instant worker wakeups.
        poll = 0.016 if active else 0.1
        self._event.wait(min(poll, timeout) if timeout is not None else poll)
        self._event.clear()
        return False

    def _discard_console_notifications(self) -> bool:
        """Consume non-key notifications and indicate if more records remain."""
        import ctypes
        from ctypes import wintypes

        # INPUT_RECORD has a WORD type, two alignment bytes and a 16-byte union.
        record = ctypes.create_string_buffer(20)
        count = wintypes.DWORD()
        for _ in range(64):
            if not self._kernel.PeekConsoleInputW(self._console, record, 1, ctypes.byref(count)) or not count.value:
                return False
            event_type, key_down, _, virtual_key, _, char, _ = struct.unpack("<H2xiHHHHI", record.raw)
            # Ordinary key-up records can remain after getwch consumes a
            # key press. Alt release can carry a composed character.
            key_press = key_down and (char or virtual_key not in (0x10, 0x11, 0x12))
            alt_character = not key_down and virtual_key == 0x12 and char
            if event_type == 1 and (key_press or alt_character):
                return True
            if not self._kernel.ReadConsoleInputW(self._console, record, 1, ctypes.byref(count)):
                return True
            self.resized |= event_type == 4  # WINDOW_BUFFER_SIZE_EVENT
        return True

    def close(self) -> None:
        with self._lock:
            if self._pipe is not None:
                for fd in self._pipe:
                    os.close(fd)
                self._pipe = None
            if self._native_event is not None:
                self._kernel.CloseHandle(self._native_event)
                self._native_event = None
            if self._native_timer is not None:
                self._kernel.CloseHandle(self._native_timer)
                self._native_timer = None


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
                    # Enable window-size records and virtual terminal input.
                    raw_mode = (mode.value & ~(0x0001 | 0x0002 | 0x0004 | 0x0040)) | 0x0008 | 0x0080
                    kernel32.SetConsoleMode(self._input_handle, raw_mode)
                self._old_cp = kernel32.GetConsoleOutputCP()
                kernel32.SetConsoleOutputCP(65001)  # UTF-8
            except Exception:
                pass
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
                except Exception:
                    pass
        elif self._old_settings is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)


def _prepare_terminal_output() -> None:
    # Set console to UTF-8 on Windows before any render -- avoids garbled
    # CJK on Chinese/Japanese systems where the default code page may be
    # 936/932 (the _RawModeContext also sets this, but enters AFTER the
    # first _render_screen call).
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except Exception:
            pass


def _read_ready_input() -> str | bytes | None:
    """Drain available input after a wakeup, returning None on Unix EOF."""
    from . import app

    if sys.platform == "win32":
        keys = []
        while ch := app._win_read_one_key():
            keys.append(ch)
        return "".join(keys)

    import select

    fd = sys.stdin.fileno()
    raw = os.read(fd, 4096)
    if not raw:
        return None
    chunks = [raw]
    while select.select([fd], [], [], 0)[0]:
        more = os.read(fd, 4096)
        if not more:
            break
        chunks.append(more)
    return b"".join(chunks)
