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
        self.resized = self._skip_console_once = False
        self._console = self._native_event = self._native_timer = self._kernel = None
        if sys.platform != "win32":
            self._pipe = os.pipe()
            for fd in self._pipe:
                os.set_blocking(fd, False)
            return
        import ctypes
        from ctypes import wintypes

        try:
            k = ctypes.windll.kernel32  # type: ignore[attr-defined]
            H, D, B, P = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.POINTER
            k.GetStdHandle.restype = H
            k.GetConsoleMode.argtypes = [H, P(D)]
            k.CreateEventW.argtypes, k.CreateEventW.restype = [ctypes.c_void_p, B, B, wintypes.LPCWSTR], H
            k.WaitForMultipleObjects.argtypes, k.WaitForMultipleObjects.restype = [D, P(H), B, D], D
            for fn in (k.SetEvent, k.CloseHandle):
                fn.argtypes = [H]
            for fn in (k.PeekConsoleInputW, k.ReadConsoleInputW):
                fn.argtypes = [H, ctypes.c_void_p, D, P(D)]
            console = k.GetStdHandle(-10)
            if k.GetConsoleMode(console, ctypes.byref(D())):
                if ev := k.CreateEventW(None, False, False, None):
                    self._native_event, self._console, self._kernel = ev, console, k
                    self._native_timer = self._open_precise_timer()
        except (AttributeError, OSError, TypeError, ValueError):
            pass

    def _open_precise_timer(self) -> Any:
        import ctypes
        from ctypes import wintypes

        create = getattr(self._kernel, "CreateWaitableTimerExW", None)
        if create is None:
            return None
        create.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        create.restype = wintypes.HANDLE
        self._kernel.SetWaitableTimer.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_longlong),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
        ]
        return create(None, None, 2, 0x100002)

    def notify(self) -> None:
        with self._lock:
            if self._pipe is not None:
                try:
                    os.write(self._pipe[1], b"\0")
                except BlockingIOError:
                    pass
            elif self._native_event is not None:
                self._kernel.SetEvent(self._native_event)
            else:
                self._event.set()

    def wait(self, timeout: float | None, *, active: bool) -> bool:
        if self._pipe is not None:
            import select

            fd, read_fd = sys.stdin.fileno(), self._pipe[0]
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
            result = self._kernel.WaitForMultipleObjects(
                len(handles), (wintypes.HANDLE * len(handles))(*handles), False, millis
            )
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

        poll = 0.016 if active else 0.1
        self._event.wait(min(poll, timeout) if timeout is not None else poll)
        self._event.clear()
        return False

    def _discard_console_notifications(self) -> bool:
        import ctypes
        from ctypes import wintypes

        record, count = ctypes.create_string_buffer(20), wintypes.DWORD()
        for _ in range(64):
            if not self._kernel.PeekConsoleInputW(self._console, record, 1, ctypes.byref(count)) or not count.value:
                return False
            ev_type, key_down, _, vk, _, char, _ = struct.unpack("<H2xiHHHHI", record.raw)
            if ev_type == 1 and (
                (key_down and (char or vk not in (0x10, 0x11, 0x12))) or (not key_down and vk == 0x12 and char)
            ):
                return True
            if not self._kernel.ReadConsoleInputW(self._console, record, 1, ctypes.byref(count)):
                return True
            self.resized |= ev_type == 4
        return True

    def close(self) -> None:
        with self._lock:
            if self._pipe is not None:
                for fd in self._pipe:
                    os.close(fd)
                self._pipe = None
            for attr in ("_native_event", "_native_timer"):
                if (handle := getattr(self, attr)) is not None:
                    self._kernel.CloseHandle(handle)
                    setattr(self, attr, None)


_WIN_SCANCODE_TO_ANSI: dict[int, str] = {
    31: "\x1bs",
    47: "\x1bv",
    72: "\x1b[A",
    80: "\x1b[B",
    77: "\x1b[C",
    75: "\x1b[D",
    71: "\x1b[H",
    79: "\x1b[F",
    73: "\x1b[5~",
    81: "\x1b[6~",
    83: "\x1b[3~",
    82: "\x1b[2~",
    152: "\x1b[1;3A",
    160: "\x1b[1;3B",
    157: "\x1b[1;3C",
    155: "\x1b[1;3D",
    141: "\x1b[1;5A",
    145: "\x1b[1;5B",
    116: "\x1b[1;5C",
    115: "\x1b[1;5D",
    146: "\x1b[2;5~",
}


def _win_read_one_key() -> str:
    import msvcrt

    if not msvcrt.kbhit():
        return ""
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        return _WIN_SCANCODE_TO_ANSI.get(ord(msvcrt.getwch()), "") if msvcrt.kbhit() else "\x1b"
    return ch


class _RawModeContext:
    """Context manager for raw terminal mode on Unix and Windows."""

    def __init__(self) -> None:
        self._old_settings: Any = None
        self._old_cp: int | None = None
        self._old_input_mode: int | None = None
        self._input_handle: Any = None

    def __enter__(self) -> _RawModeContext:
        if sys.platform == "win32":
            from pepsicode.tui.screen import _enable_windows_vt_processing

            _enable_windows_vt_processing()
            try:
                import ctypes
                import ctypes.wintypes as wintypes

                k = ctypes.windll.kernel32  # type: ignore[attr-defined]
                k.GetStdHandle.restype = wintypes.HANDLE
                k.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                k.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                self._input_handle = k.GetStdHandle(-10)
                mode = wintypes.DWORD()
                if k.GetConsoleMode(self._input_handle, ctypes.byref(mode)):
                    self._old_input_mode = mode.value
                    k.SetConsoleMode(self._input_handle, (mode.value & ~0x0047) | 0x0088)
                self._old_cp = k.GetConsoleOutputCP()
                k.SetConsoleOutputCP(65001)
            except Exception:
                pass
        else:
            import termios

            fd = sys.stdin.fileno()
            self._old_settings = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            new[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON)
            new[2] = (new[2] & ~(termios.CSIZE | termios.PARENB)) | termios.CS8
            new[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
            new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
            termios.tcsetattr(fd, termios.TCSAFLUSH, new)
        return self

    def __exit__(self, *_: Any) -> None:
        if sys.platform == "win32":
            if self._old_cp is not None or self._old_input_mode is not None:
                try:
                    import ctypes

                    k = ctypes.windll.kernel32  # type: ignore[attr-defined]
                    if self._old_input_mode is not None:
                        k.SetConsoleMode(self._input_handle, self._old_input_mode)
                    if self._old_cp is not None:
                        k.SetConsoleOutputCP(self._old_cp)
                except Exception:
                    pass
        elif self._old_settings is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)


def _prepare_terminal_output() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except Exception:
            pass


def _read_ready_input() -> str | bytes | None:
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
        if not (more := os.read(fd, 4096)):
            break
        chunks.append(more)
    return b"".join(chunks)
