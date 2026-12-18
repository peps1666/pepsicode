from __future__ import annotations

import subprocess
import sys
from typing import Any


class WindowsProcessJob:
    def __init__(self, process: subprocess.Popen) -> None:
        import ctypes
        from ctypes import wintypes

        k = self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE
        k.AssignProcessToJobObject.argtypes, k.AssignProcessToJobObject.restype = (
            [wintypes.HANDLE, wintypes.HANDLE],
            wintypes.BOOL,
        )
        k.TerminateJobObject.argtypes, k.TerminateJobObject.restype = [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL
        k.CloseHandle.argtypes, k.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        self._handle = k.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not k.AssignProcessToJobObject(self._handle, int(process._handle)):  # type: ignore[attr-defined]
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def terminate(self) -> None:
        import ctypes

        if self._handle and not self._kernel.TerminateJobObject(self._handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


_startupinfo: subprocess.STARTUPINFO | None = None
_creationflags: int = 0


def _ensure_win_startupinfo() -> tuple[subprocess.STARTUPINFO | None, int]:
    global _startupinfo, _creationflags
    if sys.platform != "win32":
        return None, 0
    if _startupinfo is None:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        _startupinfo, _creationflags = si, 0x08000000
    return _startupinfo, _creationflags


def _apply_hide_defaults(kwargs: dict[str, Any]) -> None:
    si, cf = _ensure_win_startupinfo()
    if si is not None and "startupinfo" not in kwargs:
        kwargs["startupinfo"] = si
    if cf:
        kwargs["creationflags"] = cf | kwargs.get("creationflags", 0)


def hide_window_kwargs(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    kwargs = dict(extra) if extra else {}
    _apply_hide_defaults(kwargs)
    return kwargs


def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    _apply_hide_defaults(kwargs)
    return subprocess.run(*args, **kwargs)


def Popen(*args: Any, **kwargs: Any) -> subprocess.Popen:  # noqa: N802
    _apply_hide_defaults(kwargs)
    return subprocess.Popen(*args, **kwargs)
