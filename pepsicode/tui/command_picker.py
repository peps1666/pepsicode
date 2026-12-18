"""Small, keyboard-driven menus for slash commands."""

from __future__ import annotations

from dataclasses import dataclass, field

from pepsicode.tui.chrome import (
    ACCENT,
    BOLD,
    BRIGHT_WHITE,
    HIGHLIGHT_BG,
    RESET,
    SUBTLE,
    TEXT,
    frame_modal_box,
    paint_row,
    picker_window,
    render_divider,
    truncate_plain,
)


@dataclass(frozen=True)
class CommandOption:
    label: str
    value: str
    description: str = ""
    draft: bool = False


@dataclass
class CommandPicker:
    title: str
    options: list[CommandOption] = field(default_factory=list)
    selected: int = 0
    note: str = ""


def _clean(text: str) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in text)


def render_command_picker(picker: CommandPicker, cols: int, rows: int) -> list[str]:
    cols, rows = max(10, cols), max(5, rows)
    box_w = min(max(8, cols - 2), 82)
    content_w = max(4, box_w - 4) if box_w >= 10 else box_w
    compact = rows < 11 or box_w < 30
    header = (
        [f"{SUBTLE}{_clean(picker.note)}{RESET}", *([render_divider(content_w)] if not compact else [])]
        if picker.note
        else []
    )
    avail = max(1, rows - (2 if box_w >= 10 else 0) - len(header))
    selected = min(picker.selected, max(0, len(picker.options) - 1))
    start, end = picker_window(selected, len(picker.options), avail)
    lines: list[str] = []
    for idx in range(start, end):
        opt = picker.options[idx]
        label = _clean(opt.label)
        desc = f"  ·  {_clean(opt.description)}" if opt.description else ""
        if idx == selected:
            lines.append(
                paint_row(
                    truncate_plain(
                        f"{ACCENT}{BOLD}>{RESET} {BRIGHT_WHITE}{BOLD}{label}{RESET}{SUBTLE}{desc}{RESET}", content_w
                    ),
                    content_w,
                    HIGHLIGHT_BG,
                )
            )
        else:
            lines.append(truncate_plain(f"  {TEXT}{label}{RESET}{SUBTLE}{desc}{RESET}", content_w))
    if not lines:
        lines = [f"{SUBTLE}没有可选择的项目{RESET}"]
    counter = f"{selected + 1 if picker.options else 0}/{len(picker.options)}"
    return frame_modal_box(
        header + lines,
        box_w,
        cols,
        rows,
        title=_clean(picker.title),
        right_title=counter,
        footer=f"{SUBTLE}↑/↓ 选择 · Enter 确认 · Esc 取消{RESET}",
    )
