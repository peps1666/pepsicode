"""Terminal chrome primitives and compatibility exports for rendering helpers."""

from __future__ import annotations

from itertools import groupby
from pathlib import Path
from typing import Any

from pepsicode.version import DISPLAY_VERSION

from .diff_render import colorize_unified_diff_block, style_diff_lines  # noqa: F401
from .permission_prompt import (  # noqa: F401
    get_permission_prompt_max_scroll_offset,
    render_permission_prompt,
)
from .text_layout import (  # noqa: F401
    _ANSI_RE,
    _ansi_spans,
    _cached_terminal_size,
    _stripped_display_width,
    char_display_width,
    invalidate_terminal_size_cache,
    pad_plain,
    paint_row,
    string_display_width,
    strip_ansi,
    truncate_path_middle,
    truncate_plain,
    wrap_panel_body_line,
    wrap_text,
)
from .theme import (  # noqa: F401
    ACCENT,
    BOLD,
    BORDER,
    BORDER_DIM,
    BRAND_LIME,
    BRAND_LIME_DIM,
    BRIGHT_CYAN,
    BRIGHT_RED,
    BRIGHT_WHITE,
    CYAN,
    DIFF_ADD_BG,
    DIFF_DEL_BG,
    DIM,
    GREEN,
    HIGHLIGHT_BG,
    ITALIC,
    MAGENTA,
    PLAN_ACCENT,
    PROGRESS_TRACK_BG,
    RED,
    RESET,
    REVERSE,
    SUBTLE,
    SURFACE_BG,
    TEXT,
    TEXT_FAINT,
    USER_BG,
    YELLOW,
)

ICON_PROMPT = ICON_ARROW = ">"
ICON_SUCCESS = "[OK]"
ICON_ERROR = "[X]"
ICON_DIVIDER = "-"
ICON_DOT = "·"
APP_VERSION = DISPLAY_VERSION
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_BAR_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉", "█")
_PANEL_ICONS = {
    "pepsicode": "◆",
    "session feed": "◆",
    "prompt": ICON_PROMPT,
    "activity": ICON_DIVIDER,
    "action required": "◆",
}
_CAT_COLORS = {"Session": CYAN, "Tools": BRAND_LIME, "Status": YELLOW, "Files": MAGENTA, "General": SUBTLE}


def spinner_char(frame: int) -> str:
    return SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]


def render_pill(label: str, fg: str, bg: str = "") -> str:
    return f"{bg}{fg}{BOLD} {label} {RESET}" if bg else f"{fg}{BOLD}{label}{RESET}"


def render_progress_bar(percent: float, width: int = 8) -> str:
    width = max(2, width)
    clamped = max(0.0, min(100.0, percent))
    total_eighths = width * 8
    units = 0 if clamped < 1.0 else min(total_eighths, max(1, round(clamped / 100.0 * total_eighths)))
    full, rem = divmod(units, 8)
    color = BRIGHT_RED if clamped >= 85.0 else YELLOW if clamped >= 65.0 else BRAND_LIME
    empty = width - full - (1 if rem else 0)
    bar = f"{'█' * full}{_BAR_BLOCKS[rem]}"
    if PROGRESS_TRACK_BG:
        return f"{PROGRESS_TRACK_BG}{color}{bar}{' ' * empty}{RESET}"
    return f"{color}{bar}{BORDER_DIM}{'░' * empty}{RESET}"


def render_divider(width: int, label: str = "", color: str = BORDER_DIM) -> str:
    width = max(1, width)
    if not label or width < 8:
        return f"{color}{'─' * width}{RESET}"
    tag = truncate_plain(f" {label} ", max(1, width - 4))
    rem = max(0, width - string_display_width(tag))
    left = min(2, rem)
    return f"{color}{'─' * left}{RESET}{SUBTLE}{tag}{RESET}{color}{'─' * max(0, rem - left)}{RESET}"


def _box_edge(
    left_ch: str, right_ch: str, inner_w: int, left_label: str = "", right_label: str = "", border_color: str = BORDER
) -> str:
    if left_label and right_label and inner_w >= 11:
        r_txt = truncate_plain(
            f" {right_label} ", min(string_display_width(f" {right_label} "), max(4, (inner_w - 3) // 2))
        )
        r_w = string_display_width(r_txt)
        if inner_w - 3 - r_w >= 4:
            l_txt = truncate_plain(f" {left_label} ", inner_w - 3 - r_w)
            mid = max(1, inner_w - 2 - string_display_width(l_txt) - r_w)
            return f"{border_color}{left_ch}─{RESET}{l_txt}{RESET}{border_color}{'─' * mid}{RESET}{r_txt}{RESET}{border_color}─{right_ch}{RESET}"
    if left_label and inner_w - 2 >= 4:
        l_txt = truncate_plain(f" {left_label} ", inner_w - 2)
        return f"{border_color}{left_ch}─{RESET}{l_txt}{RESET}{border_color}{'─' * max(1, inner_w - 1 - string_display_width(l_txt))}{right_ch}{RESET}"
    if right_label and inner_w - 2 >= 4:
        r_txt = truncate_plain(f" {right_label} ", inner_w - 2)
        return f"{border_color}{left_ch}{'─' * max(1, inner_w - 1 - string_display_width(r_txt))}{RESET}{r_txt}{RESET}{border_color}─{right_ch}{RESET}"
    return f"{border_color}{left_ch}{'─' * inner_w}{right_ch}{RESET}"


def render_box(
    lines: list[str],
    width: int,
    *,
    title: str = "",
    right_title: str = "",
    footer: str = "",
    border_color: str = BORDER,
    fill_bg: str = "",
    pad_x: int = 1,
) -> list[str]:
    width = max(0, width)
    if width == 0:
        return []
    if width < 10:
        out = [truncate_plain(title, width)] if title else []
        out.extend(truncate_plain((" " * pad_x + ln) if width >= pad_x + 4 else ln, width) for ln in lines)
        if footer:
            out.append(truncate_plain(footer, width))
        return out
    inner_w = width - 2
    pad_x = max(0, pad_x)
    if inner_w < 2 * pad_x + 1:
        pad_x = 0
    content_w = max(1, inner_w - 2 * pad_x)
    pad = " " * pad_x
    res = [_box_edge("╭", "╮", inner_w, title, right_title, border_color)]
    for line in lines:
        cell = f"{pad}{pad_plain(truncate_plain(line, content_w), content_w)}{pad}"
        inner = paint_row(cell, inner_w, fill_bg) if fill_bg else f"{cell}{RESET}"
        res.append(f"{border_color}│{RESET}{inner}{border_color}│{RESET}")
    res.append(_box_edge("╰", "╯", inner_w, footer, "", border_color))
    return res


def center_box_frame(box_lines: list[str], cols: int, rows: int) -> list[str]:
    usable_cols, rows = max(1, cols - 1), max(1, rows)
    box_w = max((string_display_width(line) for line in box_lines), default=0)
    left_pad = max(0, (usable_cols - box_w) // 2)
    padded = [(" " * left_pad + line) if left_pad else line for line in box_lines]
    if len(padded) >= rows:
        return [truncate_plain(line, usable_cols) for line in padded[:rows]]
    top_pad = min(3, (rows - len(padded)) // 3) if rows >= len(padded) + 4 else 0
    frame = [""] * top_pad + padded
    frame += [""] * max(0, rows - len(frame))
    return [truncate_plain(line, usable_cols) for line in frame[:rows]]


def picker_window(selected: int, total: int, capacity: int) -> tuple[int, int]:
    if total <= 0:
        return 0, 0
    limit = max(1, capacity)
    start = max(0, min(selected - limit // 2, total - limit))
    return start, min(total, start + limit)


def frame_modal_box(
    lines: list[str], box_w: int, cols: int, rows: int, *, title: str, right_title: str, footer: str
) -> list[str]:
    boxed = render_box(
        lines,
        box_w,
        title=f"{BRAND_LIME}◆ {BOLD}{title}{RESET}",
        right_title=f"{SUBTLE}{right_title}{RESET}",
        footer=footer,
        border_color=BORDER,
    )
    return (
        [truncate_plain(ln, max(1, cols - 1)) for ln in boxed[:rows]]
        if len(boxed) > rows
        else center_box_frame(boxed, cols, rows)
    )


def render_panel(title: str, body: str, right_title: str | None = None, min_body_lines: int = 0) -> str:
    width = max(8, _cached_terminal_size()[0] - 1)
    icon = _PANEL_ICONS.get(title.lower(), "")
    title_display = f"{f'{ACCENT}{icon} {RESET}' if icon else ''}{ACCENT}{BOLD}{title}{RESET}"
    right_display = f"{SUBTLE}{right_title}{RESET}" if right_title else ""
    wrapped = [row for bl in (body.splitlines() if body else []) for row in wrap_panel_body_line(bl, width)]
    wrapped.extend([""] * max(0, min_body_lines - len(wrapped)))
    return "\n".join(render_box(wrapped, width, title=title_display, right_title=right_display, border_color=BORDER))


def render_banner(runtime: dict | None, cwd: str, permission_summary: list[str], session: dict[str, int]) -> str:
    model = runtime.get("model", "not-configured") if runtime else "not-configured"
    provider = (
        runtime["baseUrl"].replace("https://", "").replace("http://", "").split("/")[0]
        if runtime and runtime.get("baseUrl")
        else "offline"
    )
    cwd_path = Path(cwd)
    return "\n".join(
        [
            f"{BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}  {SUBTLE}{APP_VERSION}{RESET}",
            f"{CYAN}{cwd_path.name or str(cwd_path)}{RESET}  {TEXT}{model}{RESET}  {SUBTLE}{provider}{RESET}",
            f"{SUBTLE}{session.get('messageCount', 0)} msgs  ·  {session.get('transcriptCount', 0)} events{RESET}",
        ]
    )


def render_status_line(status: str | None) -> str:
    return f"{ACCENT}{ICON_DOT}{RESET} {f'{YELLOW}{BOLD}{status}{RESET}' if status else f'{DIM}Ready{RESET}'}"


def render_tool_panel(
    active_tool: str | None, recent_tools: list[dict[str, str]], background_tasks: list[dict[str, Any]] | None = None
) -> str:
    parts = [f"{ACCENT}{ICON_DOT}{RESET} {YELLOW}{active_tool}{RESET}"] if active_tool else []
    parts.extend(
        f"{SUBTLE}bg:{t.get('label', 'task')}{RESET}" for t in (background_tasks or []) if t.get("status") == "running"
    )
    if not parts and not recent_tools:
        parts.append(f"{SUBTLE}idle{RESET}")
    else:
        for tool in recent_tools[-3:]:
            ok = tool.get("status") == "success"
            parts.append(
                f"{GREEN if ok else RED}{ICON_SUCCESS if ok else ICON_ERROR} {tool.get('name', 'tool')}{RESET}"
            )
    return f"{SUBTLE}tools{RESET}  " + "  ".join(parts)


def render_footer_bar(
    status: str | None,
    tools_enabled: bool,
    skills_enabled: bool,
    background_tasks: list[dict[str, Any]] | None = None,
    mode: str = "auto",
    plan: bool = False,
) -> str:
    width, _ = _cached_terminal_size()
    risky = mode in {"full_access", "trust_commands"}
    left = (
        f"{BRIGHT_CYAN if plan else ACCENT}{BOLD}{'PLAN ' if plan else 'BUILD'}{RESET} "
        f"{YELLOW if risky else SUBTLE}mode: {mode}{' 高风险' if risky else ''}{RESET}  {render_status_line(status)}"
    )
    parts = [f"{SUBTLE}{name}{RESET}" for name, on in (("tools", tools_enabled), ("skills", skills_enabled)) if on]
    right = f"{SUBTLE}{' · '.join(parts)}{RESET}" if parts else ""
    gap = max(1, width - string_display_width(left) - string_display_width(right))
    return f"{left}{' ' * gap}{right}"


def _format_cmd_row(
    usage: str, desc: str, usage_col: int, content_w: int, selected: bool, *, shortcut: str | None = None
) -> str:
    u_pad = pad_plain(truncate_plain(usage, usage_col), usage_col)
    desc_budget = max(0, content_w - usage_col - (6 if shortcut is not None else 4))
    d_str = truncate_plain(desc, desc_budget) if desc_budget >= 4 else ""
    sc = f"{SUBTLE}{shortcut}{RESET} " if shortcut is not None else ""
    if selected:
        txt = f"{ACCENT}{BOLD}{ICON_ARROW}{RESET} {sc}{BRIGHT_WHITE}{BOLD}{u_pad}{RESET}" + (
            f"  {TEXT}{d_str}{RESET}" if d_str else ""
        )
        return paint_row(truncate_plain(txt, content_w), content_w, HIGHLIGHT_BG)
    return f"  {sc}{TEXT}{u_pad}{RESET}" + (f"  {SUBTLE}{d_str}{RESET}" if d_str else "")


def render_slash_menu(
    commands: list[Any], selected_index: int, max_rows: int | None = None, width: int | None = None
) -> str:
    if not commands:
        return f"{SUBTLE}no commands{RESET}"
    width = max(8, _cached_terminal_size()[0] if width is None else width)
    if max_rows is not None:
        max_rows = max(1, max_rows)
        selected_index = max(0, min(selected_index, len(commands) - 1))
        if max_rows >= 4 and width >= 24:
            start, end = picker_window(selected_index, len(commands), max_rows - 2)
            visible = commands[start:end]
            content_w = max(4, width - 4)
            u_col = min(
                20,
                max((string_display_width(getattr(c, "usage", str(c))) for c in visible), default=8),
                max(6, content_w // 2),
            )
            body = [
                _format_cmd_row(
                    getattr(c, "usage", str(c)),
                    getattr(c, "description", ""),
                    u_col,
                    content_w,
                    start + i == selected_index,
                )
                for i, c in enumerate(visible)
            ]
            boxed = render_box(
                body,
                width,
                title=f"{ACCENT}{BOLD}/ commands{RESET}",
                right_title=f"{SUBTLE}{selected_index + 1}/{len(commands)}{RESET}",
                footer=f"{SUBTLE}↑/↓ 选择 · Tab/Enter 确认 · Esc 关闭{RESET}",
                border_color=BORDER,
            )
            return "\n".join(truncate_plain(row, width) for row in boxed[:max_rows])
        start, end = picker_window(selected_index, len(commands), max(1, max_rows - 1) if max_rows >= 2 else 1)
        rows = []
        for idx in range(start, end):
            cmd = commands[idx]
            label = truncate_plain(
                f" {ICON_ARROW if idx == selected_index else ' '} {getattr(cmd, 'usage', str(cmd))}  {getattr(cmd, 'description', '')}",
                width,
            )
            rows.append(
                paint_row(f"{ACCENT}{BOLD}{label}{RESET}", width, HIGHLIGHT_BG)
                if idx == selected_index
                else f"{SUBTLE}{label}{RESET}"
            )
        if max_rows >= 2:
            rows.append(f" {SUBTLE}{selected_index + 1}/{len(commands)} · ↑/↓{RESET}")
        return "\n".join(truncate_plain(row, width) for row in rows[:max_rows])
    content_w = max(8, width - 4) if width >= 24 else max(4, width)
    u_col = min(
        22,
        max((string_display_width(getattr(c, "usage", str(c))) for c in commands), default=8),
        max(6, content_w // 2),
    )
    rows, flat = [], 0
    for cat_idx, (cat, grp) in enumerate(groupby(commands, key=lambda c: getattr(c, "category", "General"))):
        if cat_idx:
            rows.append("")
        rows.append(f"{_CAT_COLORS.get(cat, SUBTLE)}{BOLD}{cat}{RESET}")
        for cmd in grp:
            sc = str(flat + 1) if flat < 9 else " "
            rows.append(
                _format_cmd_row(
                    getattr(cmd, "usage", str(cmd)),
                    getattr(cmd, "description", ""),
                    u_col,
                    content_w,
                    flat == selected_index,
                    shortcut=sc,
                )
            )
            flat += 1
    if width >= 24:
        return "\n".join(
            render_box(
                rows,
                width,
                title=f"{ACCENT}{BOLD}/ commands{RESET}",
                right_title=f"{SUBTLE}Tab/Enter select{RESET}",
                footer=f"{SUBTLE}↑/↓ or 1-9 select · Esc close{RESET}",
                border_color=BORDER,
            )
        )
    return "\n".join(truncate_plain(row, width) for row in rows)
