from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field
from typing import Literal, Union

_SGR_MOUSE_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_CSI_CURSOR_RE = re.compile(r"^\x1b\[(?:1;(\d+))?([A-DF-H])")
_MODIFY_OTHER_KEYS_RE = re.compile(r"^\x1b\[27;(\d+);(\d+)~")
_CSI_U_RE = re.compile(r"^\x1b\[(\d+);(\d+)u")
_CSI_TILDE_RE = re.compile(r"^\x1b\[(\d+)(?:;(\d+))?~")
_CSI_OTHER_RE = re.compile(r"^\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]")
_SS3_RE = re.compile(r"^\x1bO([A-DF-H])")
_ESC_CHAR_RE = re.compile(r"^\x1b([^\x1b\[O])")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

_CURSOR_NAMES = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}
_TILDE_NAMES = {1: "home", 2: "insert", 3: "delete", 4: "end", 5: "pageup", 6: "pagedown", 7: "home", 8: "end"}
_CTRL_CP_NAMES = {66: "b", 98: "b", 67: "c", 99: "c", 74: "j", 106: "j", 88: "x", 120: "x"}
CTRL_CHAR_TO_NAME: dict[str, str] = {
    "\x01": "a",
    "\x02": "b",
    "\x03": "c",
    "\x05": "e",
    "\x07": "g",
    "\x0e": "n",
    "\x0f": "o",
    "\x10": "p",
    "\x15": "u",
    "\x16": "v",
    "\x18": "x",
}


@dataclass(frozen=True)
class KeyEvent:
    name: str
    ctrl: bool
    meta: bool
    kind: str = "key"
    shift: bool = False


@dataclass(frozen=True)
class TextEvent:
    text: str
    ctrl: bool
    meta: bool
    kind: str = "text"


@dataclass(frozen=True)
class PasteEvent:
    text: str
    kind: str = "paste"


@dataclass(frozen=True)
class WheelEvent:
    direction: Literal["up", "down"]
    kind: str = "wheel"
    x: int | None = field(default=None, compare=False)
    y: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class MouseEvent:
    action: Literal["press", "drag", "release"]
    x: int
    y: int
    kind: str = "mouse"


ParsedInputEvent = Union[KeyEvent, TextEvent, PasteEvent, WheelEvent, MouseEvent]


@dataclass(frozen=True)
class ParseResult:
    events: list[ParsedInputEvent]
    rest: str


def _normalize_utf16_surrogates(text: str, pending_high: str = "", *, flush: bool = False) -> tuple[str, str]:
    if pending_high:
        text = pending_high + text
    if not text or not _SURROGATE_RE.search(text):
        return text, ""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        code = ord(text[i])
        if 0xD800 <= code <= 0xDBFF:
            if i + 1 < n and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF:
                out.append(chr(((code - 0xD800) << 10) + (ord(text[i + 1]) - 0xDC00) + 0x10000))
                i += 2
                continue
            if i + 1 == n and not flush:
                return "".join(out), text[i]
            out.append("\ufffd")
        elif 0xDC00 <= code <= 0xDFFF:
            out.append("\ufffd")
        else:
            out.append(text[i])
        i += 1
    return "".join(out), ""


class TerminalInputDecoder:
    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._remainder = ""
        self._pending_surrogate = ""

    def feed(self, chunk: str | bytes) -> list[ParsedInputEvent]:
        text = self._decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        text, self._pending_surrogate = _normalize_utf16_surrogates(text, self._pending_surrogate)
        result = parse_input_chunk(self._remainder + text)
        self._remainder = result.rest
        return result.events


def _decode_mouse_button(button: int, x: int, y: int, released: bool) -> ParsedInputEvent | None:
    if (button & 0x43) == 0x40:
        return WheelEvent(direction="up", x=x, y=y)
    if (button & 0x43) == 0x41:
        return WheelEvent(direction="down", x=x, y=y)
    if button & 0x40:
        return None
    if released:
        return MouseEvent(action="release", x=x, y=y)
    return MouseEvent(action="drag" if button & 0x20 else "press", x=x, y=y) if (button & 0x03) == 0 else None


def maybe_need_more_for_escape_sequence(chunk: str) -> bool:
    if not chunk or chunk[0] != "\x1b":
        return False
    if len(chunk) == 1:
        return True
    if chunk[1] == "[":
        if len(chunk) >= 3 and chunk[2] == "M":
            return len(chunk) < 6
        intermediate = False
        for c in chunk[2:]:
            if "\x40" <= c <= "\x7e":
                return False
            if "\x20" <= c <= "\x2f":
                intermediate = True
            elif not ("\x30" <= c <= "\x3f" and not intermediate):
                return False
        return True
    return chunk[1] == "O" and len(chunk) < 3


def _decode_csi_modifiers(mod_str: str | None) -> tuple[bool, bool, bool]:
    mod = (int(mod_str) if mod_str else 1) - 1
    return bool(mod & 4), bool(mod & 2), bool(mod & 1)


def _decode_extended_key(codepoint: int, mod_str: str | None) -> KeyEvent | None:
    ctrl, meta, shift = _decode_csi_modifiers(mod_str)
    if codepoint == 13:
        return KeyEvent(name="return", ctrl=ctrl, meta=meta, shift=shift)
    if ctrl and (name := _CTRL_CP_NAMES.get(codepoint)):
        return KeyEvent(name=name, ctrl=True, meta=meta, shift=shift)
    return None


def parse_escape_sequence(chunk: str) -> tuple[ParsedInputEvent | None, int]:
    if not chunk or chunk[0] != "\x1b":
        return None, 0
    if len(chunk) == 1:
        return KeyEvent(name="escape", ctrl=False, meta=False), 1
    if m := _SGR_MOUSE_RE.match(chunk):
        button, x, y = (int(m.group(n)) for n in (1, 2, 3))
        return _decode_mouse_button(button, x - 1, y - 1, m.group(4) == "m"), m.end()
    if chunk.startswith("\x1b[M") and len(chunk) >= 6:
        button = ord(chunk[3]) - 32
        return _decode_mouse_button(button, ord(chunk[4]) - 33, ord(chunk[5]) - 33, (button & 0x43) == 0x03), 6
    if m := _CSI_CURSOR_RE.match(chunk):
        ctrl, meta, _ = _decode_csi_modifiers(m.group(1))
        return KeyEvent(name=_CURSOR_NAMES[m.group(2)], ctrl=ctrl, meta=meta), m.end()
    if m := _MODIFY_OTHER_KEYS_RE.match(chunk):
        return _decode_extended_key(int(m.group(2)), m.group(1)), m.end()
    if m := _CSI_U_RE.match(chunk):
        return _decode_extended_key(int(m.group(1)), m.group(2)), m.end()
    if m := _CSI_TILDE_RE.match(chunk):
        ctrl, meta, _ = _decode_csi_modifiers(m.group(2))
        name = _TILDE_NAMES.get(int(m.group(1)))
        return (KeyEvent(name=name, ctrl=ctrl, meta=meta) if name else None), m.end()
    if m := _CSI_OTHER_RE.match(chunk):
        return None, m.end()
    if m := _SS3_RE.match(chunk):
        return KeyEvent(name=_CURSOR_NAMES[m.group(1)], ctrl=False, meta=False), m.end()
    if chunk.startswith(("\x1b\r", "\x1b\n")):
        return KeyEvent(name="return", ctrl=False, meta=True), 3 if chunk.startswith("\x1b\r\n") else 2
    if chunk.startswith("\x1b\t"):
        return KeyEvent(name="tab", ctrl=False, meta=True), 2
    if m := _ESC_CHAR_RE.match(chunk):
        return TextEvent(text=m.group(1), ctrl=False, meta=True), 2
    return KeyEvent(name="escape", ctrl=False, meta=False), 1


def parse_input_chunk(chunk: str) -> ParseResult:
    chunk, _ = _normalize_utf16_surrogates(chunk, flush=True)
    events: list[ParsedInputEvent] = []
    i = 0
    while i < len(chunk):
        if chunk.startswith("\x1b[200~", i):
            end = chunk.find("\x1b[201~", i + 6)
            if end < 0:
                break
            events.append(PasteEvent(text=chunk[i + 6 : end].replace("\r\n", "\n").replace("\r", "\n")))
            i = end + 6
            continue
        if i == 0 and "\x1b" not in chunk and any(c in chunk for c in "\r\n"):
            if "\r" in (trimmed := chunk.rstrip("\r\n")) or "\n" in trimmed:
                events.append(PasteEvent(text=chunk.replace("\r\n", "\n").replace("\r", "\n")))
                i = len(chunk)
                continue
        if maybe_need_more_for_escape_sequence(chunk[i:]):
            break
        char = chunk[i]
        if char == "\x1b":
            event, consumed = parse_escape_sequence(chunk[i:])
            if event:
                events.append(event)
            i += consumed
        elif char in ("\r", "\n"):
            i += 2 if char == "\r" and i + 1 < len(chunk) and chunk[i + 1] == "\n" else 1
            events.append(KeyEvent(name="return", ctrl=False, meta=False))
        elif char in ("\t", "\x7f", "\x08"):
            events.append(KeyEvent(name="tab" if char == "\t" else "backspace", ctrl=False, meta=False))
            i += 1
        elif "\x01" <= char <= "\x1a":
            if name := CTRL_CHAR_TO_NAME.get(char):
                events.append(KeyEvent(name=name, ctrl=True, meta=False))
            i += 1
        else:
            events.append(TextEvent(text=char, ctrl=False, meta=False))
            i += 1
    return ParseResult(events=events, rest=chunk[i:])
