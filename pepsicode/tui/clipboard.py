"""Copy text to the system clipboard from the terminal UI."""

from __future__ import annotations

import base64
import shutil
import subprocess
import sys

from pepsicode.subprocess_utils import hide_window_kwargs


def _copy_windows(text: str) -> bool:
    import ctypes
    import ctypes.wintypes as wintypes

    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wintypes.HGLOBAL], ctypes.c_void_p
    k32.GlobalUnlock.argtypes = k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32.SetClipboardData.argtypes, u32.SetClipboardData.restype = [wintypes.UINT, wintypes.HANDLE], wintypes.HANDLE
    data = ctypes.create_unicode_buffer(text.replace("\n", "\r\n"))
    size = ctypes.sizeof(data)
    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        if not (handle := k32.GlobalAlloc(0x0002, size)):
            return False
        if not (ptr := k32.GlobalLock(handle)):
            k32.GlobalFree(handle)
            return False
        ctypes.memmove(ptr, data, size)
        k32.GlobalUnlock(handle)
        if not u32.SetClipboardData(13, handle):
            k32.GlobalFree(handle)
            return False
        return True
    finally:
        u32.CloseClipboard()


def _copy_with_command(text: str) -> bool:
    candidates = (
        [["pbcopy"]]
        if sys.platform == "darwin"
        else [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    )
    for cmd in candidates:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            done = subprocess.run(  # noqa: S603
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
                **hide_window_kwargs(),
            )
            if done.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def _copy_osc52(text: str) -> None:
    sys.stdout.write(f"\x1b]52;c;{base64.b64encode(text.encode('utf-8')).decode('ascii')}\x07")
    sys.stdout.flush()


def copy_to_clipboard(text: str) -> None:
    try:
        copied = _copy_windows(text) if sys.platform == "win32" else _copy_with_command(text)
    except Exception:  # noqa: BLE001
        copied = False
    if not copied:
        _copy_osc52(text)
