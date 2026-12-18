"""Read a local Windows clipboard bitmap without launching a process."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import struct
import sys
import zlib

from pepsicode.tui.image_input import IMAGE_EXTENSIONS, image_from_path, image_payload

MAX_DIB_BYTES = 64 * 1024 * 1024
_STD_MASKS = (0x00FF0000, 0x0000FF00, 0x000000FF)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _dib_to_png(data: bytes) -> bytes:
    if len(data) < 40:
        raise ValueError("Clipboard bitmap is incomplete")
    hdr_sz, w, h, planes, depth, comp = struct.unpack_from("<IiiHHI", data)
    if hdr_sz < 40 or hdr_sz > len(data) or planes != 1 or w <= 0 or h == 0:
        raise ValueError("Unsupported clipboard bitmap")
    if depth not in (24, 32) or comp not in (0, 3):
        raise ValueError("Unsupported clipboard bitmap format")
    if comp == 3:
        m_off = 40 if hdr_sz >= 52 else hdr_sz
        if len(data) < m_off + 12:
            raise ValueError("Clipboard bitmap has no color masks")
        masks = struct.unpack_from("<III", data, m_off)
        px_off = hdr_sz + (12 if hdr_sz == 40 else 0)
    else:
        masks, px_off = _STD_MASKS, hdr_sz
    if any(m == 0 for m in masks):
        raise ValueError("Clipboard bitmap has invalid color masks")
    row_sz, abs_h = ((w * depth + 31) // 32) * 4, abs(h)
    if w * abs_h > 20_000_000 or px_off + row_sz * abs_h > len(data):
        raise ValueError("Clipboard bitmap is too large or incomplete")
    rows, stride, std = bytearray(), depth // 8, masks == _STD_MASKS
    shifts = [((m & -m).bit_length() - 1, m) for m in masks]
    for y in range(abs_h):
        start = px_off + (y if h < 0 else abs_h - 1 - y) * row_sz
        row = data[start : start + w * stride]
        rows.append(0)
        if std:
            rgb = bytearray(w * 3)
            rgb[0::3], rgb[1::3], rgb[2::3] = row[2::stride], row[1::stride], row[0::stride]
            rows.extend(rgb)
        else:
            for x in range(w):
                px = int.from_bytes(row[x * stride : (x + 1) * stride], "little")
                rows.extend(((px & m) >> s) * 255 // (m >> s) for s, m in shifts)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, abs_h, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(rows))
        + _png_chunk(b"IEND", b"")
    )


def read_clipboard_image() -> dict[str, str] | None:
    if sys.platform != "win32":
        raise ValueError("Image clipboard paste is currently available on Windows")
    u32, k32, sh32 = ctypes.windll.user32, ctypes.windll.kernel32, ctypes.windll.shell32  # type: ignore[attr-defined]
    U, H = wintypes.UINT, wintypes.HANDLE
    u32.RegisterClipboardFormatW.argtypes, u32.RegisterClipboardFormatW.restype = [wintypes.LPCWSTR], U
    u32.GetClipboardData.argtypes, u32.GetClipboardData.restype = [U], H
    k32.GlobalSize.argtypes, k32.GlobalSize.restype = [wintypes.HGLOBAL], ctypes.c_size_t
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wintypes.HGLOBAL], ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    sh32.DragQueryFileW.argtypes, sh32.DragQueryFileW.restype = [H, U, wintypes.LPWSTR, U], U
    if not u32.OpenClipboard(None):
        raise ValueError("Clipboard is busy; try pasting again")
    try:
        for fmt_id, is_png in ((u32.RegisterClipboardFormatW("PNG"), True), (17, False), (8, False)):
            if not u32.IsClipboardFormatAvailable(fmt_id) or not (handle := u32.GetClipboardData(fmt_id)):
                continue
            size = k32.GlobalSize(handle)
            if not 0 < size <= MAX_DIB_BYTES:
                raise ValueError("Clipboard image is too large")
            if not (ptr := k32.GlobalLock(handle)):
                continue
            try:
                raw = ctypes.string_at(ptr, size)
            finally:
                k32.GlobalUnlock(handle)
            return image_payload(raw if is_png else _dib_to_png(raw))
        if u32.IsClipboardFormatAvailable(15) and (handle := u32.GetClipboardData(15)):
            if sh32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0) == 1:
                length = sh32.DragQueryFileW(handle, 0, None, 0)
                if 0 < length < 32768:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    sh32.DragQueryFileW(handle, 0, buf, length + 1)
                    if buf.value.lower().endswith(IMAGE_EXTENSIONS):
                        return image_from_path(buf.value, "")
        return None
    finally:
        u32.CloseClipboard()
