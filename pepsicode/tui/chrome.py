"""Terminal chrome primitives and compatibility exports for rendering helpers."""

from __future__ import annotations

import os  # noqa: F401
import re  # noqa: F401
import time  # noqa: F401
import unicodedata  # noqa: F401
from functools import lru_cache  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import Any  # noqa: F401

from pepsicode.version import DISPLAY_VERSION  # noqa: F401

from .diff_render import (  # noqa: F401
    apply_word_emphasis,
    classify_diff_line,
    colorize_unified_diff_block,
    compute_changed_range,
    compute_changed_ranges,
    style_diff_lines,
)
from .permission_prompt import (  # noqa: F401
    _AUTO_EXPAND_PERMISSION_KINDS,
    _looks_like_diff_block,
    _permission_detail_lines,
    _permission_max_visible,
    colorize_edit_permission_details,
    flatten_detail_lines,
    get_permission_prompt_max_scroll_offset,
    render_permission_prompt,
    slice_visible_details,
)
from .text_layout import (  # noqa: F401
    _ANSI_RE,
    _TS_TTL,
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
    BLUE,
    BOLD,
    BORDER,
    BORDER_ACTIVE,
    BORDER_DIM,
    BRAND_LIME,
    BRAND_LIME_DIM,
    BRIGHT_BLUE,
    BRIGHT_CYAN,
    BRIGHT_GREEN,
    BRIGHT_MAGENTA,
    BRIGHT_RED,
    BRIGHT_WHITE,
    BRIGHT_YELLOW,
    BUILD_BADGE_BG,
    CODE_BG,
    CODE_FG,
    CYAN,
    DIFF_ADD_BG,
    DIFF_DEL_BG,
    DIM,
    GREEN,
    HIGHLIGHT_BG,
    ITALIC,
    MAGENTA,
    PLAN_ACCENT,
    PLAN_BADGE_BG,
    PROGRESS_TRACK_BG,
    RED,
    RESET,
    REVERSE,
    SUBTLE,
    SURFACE_BG,
    TEXT,
    TEXT_FAINT,
    UNDERLINE,
    USER_BG,
    WARN_BADGE_BG,
    YELLOW,
)

ICON_PROMPT = ">"  # >


ICON_SUCCESS = "[OK]"


ICON_ERROR = "[X]"


ICON_DIVIDER = "-"


ICON_DOT = "·"  # middle dot


ICON_ARROW = ">"


ICON_pepsicode = ICON_DOT


ICON_USER = ICON_PROMPT


ICON_ASSISTANT = ICON_DOT


ICON_TOOL = ICON_DIVIDER


ICON_PROGRESS = ICON_DOT


ICON_RUNNING = ICON_DOT


ICON_FOLDER = ICON_DOT


ICON_MODEL = ICON_DOT


ICON_PROVIDER = ICON_DOT


ICON_SKILL = ICON_DOT


ICON_MSG = ICON_DOT


ICON_EVENT = ICON_DOT


ICON_MCP = ICON_DOT


ICON_BG = ICON_DOT


ICON_LOCK = ICON_DOT


APP_NAME = "pepsicode"


APP_VERSION = DISPLAY_VERSION


def color_badge(label: str, value: str, color: str, icon: str = "") -> str:
    """Render a styled badge: icon [label] value."""
    icon_part = f"{color}{icon} " if icon else ""
    return f"{icon_part}{color}{DIM}[{label}]{RESET} {BOLD}{value}{RESET}"


def border_line(kind: str, width: int, accent: bool = False) -> str:
    """Claude-style: plain thin line, no box-drawing corners."""
    color = ACCENT if accent else BORDER
    return f"{color}{'─' * width}{RESET}"


def panel_row(left: str, width: int, right: str | None = None, border_color: str = "") -> str:
    """Simple indented row, no box-drawing borders."""
    inner_width = max(0, width - 4)
    if right:
        right = truncate_plain(right, max(0, inner_width // 2))
        l_w = string_display_width(left)
        r_w = string_display_width(right)
        gap = inner_width - l_w - r_w
        if gap < 1:
            left = truncate_plain(left, inner_width - r_w - 1)
            gap = 1
        return f"  {left}{' ' * gap}{right}"
    else:
        return f"  {pad_plain(truncate_plain(left, inner_width), inner_width)}"


def empty_panel_row(width: int) -> str:
    """Empty indented row."""
    return panel_row("", width)


SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def spinner_char(frame: int) -> str:
    """Return the braille spinner glyph for ``frame``."""
    return SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]


def render_pill(label: str, fg: str, bg: str = "") -> str:
    """Render a compact colored pill badge (padded when background is enabled)."""
    if bg:
        return f"{bg}{fg}{BOLD} {label} {RESET}"
    return f"{fg}{BOLD}{label}{RESET}"


_BAR_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉", "█")


def render_progress_bar(percent: float, width: int = 8) -> str:
    """Render a compact horizontal meter colored by utilization level."""
    width = max(2, width)
    clamped = max(0.0, min(100.0, percent))
    total_eighths = width * 8
    units = 0 if clamped < 1.0 else min(total_eighths, max(1, round(clamped / 100.0 * total_eighths)))
    full, rem = divmod(units, 8)
    partial = _BAR_BLOCKS[rem]
    if clamped >= 85.0:
        color = BRIGHT_RED
    elif clamped >= 65.0:
        color = YELLOW
    else:
        color = BRAND_LIME
    empty = width - full - (1 if rem else 0)
    if PROGRESS_TRACK_BG:
        return f"{PROGRESS_TRACK_BG}{color}{'█' * full}{partial}{' ' * empty}{RESET}"
    return f"{color}{'█' * full}{partial}{BORDER_DIM}{'░' * empty}{RESET}"


def render_divider(width: int, label: str = "", color: str = BORDER_DIM) -> str:
    """Render a clean horizontal divider, optionally with an inline label."""
    width = max(1, width)
    if not label or width < 8:
        return f"{color}{'─' * width}{RESET}"
    tag = truncate_plain(f" {label} ", max(1, width - 4))
    remaining = max(0, width - string_display_width(tag))
    left = min(2, remaining)
    right = max(0, remaining - left)
    return f"{color}{'─' * left}{RESET}{SUBTLE}{tag}{RESET}{color}{'─' * right}{RESET}"


def _box_edge(
    left_ch: str,
    right_ch: str,
    inner_w: int,
    left_label: str = "",
    right_label: str = "",
    border_color: str = BORDER,
) -> str:
    """Build a rounded top or bottom box border with optional embedded labels."""
    if not left_label and not right_label:
        return f"{border_color}{left_ch}{'─' * inner_w}{right_ch}{RESET}"

    if left_label and right_label and inner_w >= 11:
        max_right = min(string_display_width(f" {right_label} "), max(4, (inner_w - 3) // 2))
        right_txt = truncate_plain(f" {right_label} ", max_right)
        right_w = string_display_width(right_txt)
        max_left = inner_w - 3 - right_w
        if max_left >= 4:
            left_txt = truncate_plain(f" {left_label} ", max_left)
            left_w = string_display_width(left_txt)
            mid_dashes = max(1, inner_w - 2 - left_w - right_w)
            return (
                f"{border_color}{left_ch}─{RESET}{left_txt}{RESET}"
                f"{border_color}{'─' * mid_dashes}{RESET}{right_txt}{RESET}"
                f"{border_color}─{right_ch}{RESET}"
            )

    if left_label:
        max_left = inner_w - 2
        if max_left >= 4:
            left_txt = truncate_plain(f" {left_label} ", max_left)
            left_w = string_display_width(left_txt)
            right_dashes = max(1, inner_w - 1 - left_w)
            return (
                f"{border_color}{left_ch}─{RESET}{left_txt}{RESET}{border_color}{'─' * right_dashes}{right_ch}{RESET}"
            )

    if right_label:
        max_right = inner_w - 2
        if max_right >= 4:
            right_txt = truncate_plain(f" {right_label} ", max_right)
            right_w = string_display_width(right_txt)
            left_dashes = max(1, inner_w - 1 - right_w)
            return (
                f"{border_color}{left_ch}{'─' * left_dashes}{RESET}{right_txt}{RESET}{border_color}─{right_ch}{RESET}"
            )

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
    """Render lines inside a CJK-safe rounded card box, degrading cleanly on tiny widths."""
    width = max(0, width)
    if width == 0:
        return []
    if width < 10:
        out: list[str] = []
        if title:
            out.append(truncate_plain(title, width))
        for line in lines:
            row = (" " * pad_x + line) if width >= pad_x + 4 else line
            out.append(truncate_plain(row, width))
        if footer:
            out.append(truncate_plain(footer, width))
        return out

    inner_w = width - 2
    pad_x = max(0, pad_x)
    if inner_w < 2 * pad_x + 1:
        pad_x = 0
    content_w = max(1, inner_w - 2 * pad_x)

    res = [_box_edge("╭", "╮", inner_w, title, right_title, border_color)]
    for line in lines:
        clipped = truncate_plain(line, content_w)
        cell = (" " * pad_x) + pad_plain(clipped, content_w) + (" " * pad_x)
        inner = paint_row(cell, inner_w, fill_bg) if fill_bg else f"{cell}{RESET}"
        res.append(f"{border_color}│{RESET}{inner}{border_color}│{RESET}")
    res.append(_box_edge("╰", "╯", inner_w, footer, "", border_color))
    return res


def center_box_frame(box_lines: list[str], cols: int, rows: int) -> list[str]:
    """Center a modal box horizontally and gently vertically within ``(cols, rows)``."""
    usable_cols = max(1, cols - 1)
    rows = max(1, rows)
    box_w = max((string_display_width(line) for line in box_lines), default=0)
    left_pad = max(0, (usable_cols - box_w) // 2)
    padded_box = [(" " * left_pad + line) if left_pad else line for line in box_lines]
    if len(padded_box) >= rows:
        return [truncate_plain(line, usable_cols) for line in padded_box[:rows]]
    top_pad = min(3, (rows - len(padded_box)) // 3) if rows >= len(padded_box) + 4 else 0
    frame = [""] * top_pad + padded_box
    frame += [""] * max(0, rows - len(frame))
    return [truncate_plain(line, usable_cols) for line in frame[:rows]]


_PANEL_ICONS: dict[str, str] = {
    "pepsicode": "◆",
    "session feed": "◆",
    "prompt": ICON_PROMPT,
    "activity": ICON_DIVIDER,
    "action required": "◆",
}


def render_panel(title: str, body: str, right_title: str | None = None, min_body_lines: int = 0) -> str:
    """Render a rounded card panel with title, wrapped body, and optional right badge."""
    width, _ = _cached_terminal_size()
    width = max(8, width - 1)

    icon = _PANEL_ICONS.get(title.lower(), "")
    icon_str = f"{ACCENT}{icon} {RESET}" if icon else ""

    title_display = f"{icon_str}{ACCENT}{BOLD}{title}{RESET}"
    right_display = f"{SUBTLE}{right_title}{RESET}" if right_title else ""

    body_lines = body.splitlines() if body else []
    wrapped_lines: list[str] = []
    for bl in body_lines:
        wrapped_lines.extend(wrap_panel_body_line(bl, width))

    while len(wrapped_lines) < min_body_lines:
        wrapped_lines.append("")

    boxed = render_box(
        wrapped_lines,
        width,
        title=title_display,
        right_title=right_display,
        border_color=BORDER,
    )
    return "\n".join(boxed)


def render_banner(runtime: dict | None, cwd: str, permission_summary: list[str], session: dict[str, int]) -> str:
    """Dual-tone PepsiCode banner with model, workspace, and session stats."""
    model = runtime.get("model", "not-configured") if runtime else "not-configured"
    provider = "offline"
    if runtime and runtime.get("baseUrl"):
        provider = runtime["baseUrl"].replace("https://", "").replace("http://", "").split("/")[0]

    cwd_path = Path(cwd)
    folder_name = cwd_path.name or str(cwd_path)

    msg_count = session.get("messageCount", 0)
    evt_count = session.get("transcriptCount", 0)

    lines = [
        f"{BRIGHT_WHITE}{BOLD}pepsi{BRAND_LIME}code{RESET}  {SUBTLE}{APP_VERSION}{RESET}",
        f"{CYAN}{folder_name}{RESET}  {TEXT}{model}{RESET}  {SUBTLE}{provider}{RESET}",
        f"{SUBTLE}{msg_count} msgs  ·  {evt_count} events{RESET}",
    ]
    return "\n".join(lines)


def render_status_line(status: str | None) -> str:
    """Brand-accented status indicator."""
    if status:
        return f"{ACCENT}{ICON_DOT}{RESET} {YELLOW}{BOLD}{status}{RESET}"
    return f"{ACCENT}{ICON_DOT}{RESET} {DIM}Ready{RESET}"


def render_tool_panel(
    active_tool: str | None, recent_tools: list[dict[str, str]], background_tasks: list[dict[str, Any]] | None = None
) -> str:
    """Minimal tool status panel."""
    if background_tasks is None:
        background_tasks = []
    parts: list[str] = []
    if active_tool:
        parts.append(f"{ACCENT}{ICON_DOT}{RESET} {YELLOW}{active_tool}{RESET}")
    for task in background_tasks:
        if task.get("status") == "running":
            parts.append(f"{SUBTLE}bg:{task.get('label', 'task')}{RESET}")
    if not parts and not recent_tools:
        parts.append(f"{SUBTLE}idle{RESET}")
    else:
        for tool in recent_tools[-3:]:
            if tool.get("status") == "success":
                parts.append(f"{GREEN}{ICON_SUCCESS} {tool.get('name', 'tool')}{RESET}")
            else:
                parts.append(f"{RED}{ICON_ERROR} {tool.get('name', 'tool')}{RESET}")
    return f"{SUBTLE}tools{RESET}  " + "  ".join(parts)


def render_footer_bar(
    status: str | None,
    tools_enabled: bool,
    skills_enabled: bool,
    background_tasks: list[dict[str, Any]] | None = None,
    mode: str = "auto",
    plan: bool = False,
) -> str:
    """Minimal single-line footer with aligned PLAN/BUILD badge."""
    if background_tasks is None:
        background_tasks = []
    width, _ = _cached_terminal_size()
    risk = " 高风险" if mode in {"full_access", "trust_commands"} else ""
    color = YELLOW if mode in {"trust_commands", "full_access"} else SUBTLE
    left = f"{BRIGHT_CYAN if plan else ACCENT}{BOLD}{'PLAN ' if plan else 'BUILD'}{RESET} {color}mode: {mode}{risk}{RESET}  {render_status_line(status)}"

    parts = []
    if tools_enabled:
        parts.append(f"{SUBTLE}tools{RESET}")
    if skills_enabled:
        parts.append(f"{SUBTLE}skills{RESET}")
    right = f"{SUBTLE}{' · '.join(parts)}{RESET}" if parts else ""

    gap = max(1, width - string_display_width(left) - string_display_width(right))
    return f"{left}{' ' * gap}{right}"


def render_slash_menu(
    commands: list[Any], selected_index: int, max_rows: int | None = None, width: int | None = None
) -> str:
    """Render slash commands inside a clean aligned card menu."""
    if not commands:
        return f"{SUBTLE}no commands{RESET}"
    if width is None:
        width, _ = _cached_terminal_size()
    width = max(8, width)

    if max_rows is not None:
        max_rows = max(1, max_rows)
        selected_index = max(0, min(selected_index, len(commands) - 1))
        if max_rows >= 4 and width >= 24:
            limit = max(1, max_rows - 2)
            start = max(0, min(selected_index - limit // 2, len(commands) - limit))
            visible = commands[start : min(len(commands), start + limit)]
            content_w = max(4, width - 4)
            usage_col = min(20, max((string_display_width(getattr(c, "usage", str(c))) for c in visible), default=8))
            usage_col = min(usage_col, max(6, content_w // 2))
            body_rows: list[str] = []
            for offset, cmd in enumerate(visible):
                index = start + offset
                usage = getattr(cmd, "usage", str(cmd))
                desc = getattr(cmd, "description", "")
                marker = ICON_ARROW if index == selected_index else " "
                usage_padded = pad_plain(truncate_plain(usage, usage_col), usage_col)
                desc_budget = max(0, content_w - usage_col - 4)
                desc_str = truncate_plain(desc, desc_budget) if desc_budget >= 4 else ""
                if index == selected_index:
                    row_txt = f"{ACCENT}{BOLD}{marker}{RESET} {BRIGHT_WHITE}{BOLD}{usage_padded}{RESET}"
                    if desc_str:
                        row_txt += f"  {TEXT}{desc_str}{RESET}"
                    body_rows.append(paint_row(truncate_plain(row_txt, content_w), content_w, HIGHLIGHT_BG))
                else:
                    row_txt = f"  {TEXT}{usage_padded}{RESET}" + (f"  {SUBTLE}{desc_str}{RESET}" if desc_str else "")
                    body_rows.append(row_txt)
            boxed = render_box(
                body_rows,
                width,
                title=f"{ACCENT}{BOLD}/ commands{RESET}",
                right_title=f"{SUBTLE}{selected_index + 1}/{len(commands)}{RESET}",
                footer=f"{SUBTLE}↑/↓ 选择 · Tab/Enter 确认 · Esc 关闭{RESET}",
                border_color=BORDER,
            )
            return "\n".join(truncate_plain(row, width) for row in boxed[:max_rows])

        limit = max(1, max_rows - 1) if max_rows >= 2 else 1
        start = max(0, min(selected_index - limit // 2, len(commands) - limit))
        rows: list[str] = []
        for index in range(start, min(len(commands), start + limit)):
            cmd = commands[index]
            usage = getattr(cmd, "usage", str(cmd))
            desc = getattr(cmd, "description", "")
            marker = ICON_ARROW if index == selected_index else " "
            label = f" {marker} {usage}  {desc}"
            label = truncate_plain(label, width)
            if index == selected_index:
                rows.append(paint_row(f"{ACCENT}{BOLD}{label}{RESET}", width, HIGHLIGHT_BG))
            else:
                rows.append(f"{SUBTLE}{label}{RESET}")
        if max_rows >= 2:
            rows.append(f" {SUBTLE}{selected_index + 1}/{len(commands)} · ↑/↓{RESET}")
        return "\n".join(truncate_plain(row, width) for row in rows[:max_rows])

    cat_colors: dict[str, str] = {
        "Session": CYAN,
        "Tools": BRAND_LIME,
        "Status": YELLOW,
        "Files": MAGENTA,
        "General": SUBTLE,
    }

    from itertools import groupby

    grouped: list[tuple[str, list[Any]]] = []
    for cat, cmds in groupby(commands, key=lambda c: getattr(c, "category", "General")):
        grouped.append((cat, list(cmds)))

    content_w = max(8, width - 4) if width >= 24 else max(4, width)
    usage_col = min(22, max((string_display_width(getattr(c, "usage", str(c))) for c in commands), default=8))
    usage_col = min(usage_col, max(6, content_w // 2))

    rows = []
    flat_index = 0
    for cat_idx, (category, group_commands) in enumerate(grouped):
        if cat_idx > 0:
            rows.append("")
        color = cat_colors.get(category, SUBTLE)
        rows.append(f"{color}{BOLD}{category}{RESET}")

        for cmd in group_commands:
            usage = getattr(cmd, "usage", str(cmd))
            desc = getattr(cmd, "description", "")
            shortcut = str(flat_index + 1) if flat_index < 9 else " "
            usage_padded = pad_plain(truncate_plain(usage, usage_col), usage_col)
            desc_budget = max(0, content_w - usage_col - 6)
            desc_str = truncate_plain(desc, desc_budget) if desc_budget >= 4 else ""

            if flat_index == selected_index:
                line = f"{ACCENT}{BOLD}{ICON_ARROW}{RESET} {SUBTLE}{shortcut}{RESET} {BRIGHT_WHITE}{BOLD}{usage_padded}{RESET}"
                if desc_str:
                    line += f"  {TEXT}{desc_str}{RESET}"
                rows.append(paint_row(truncate_plain(line, content_w), content_w, HIGHLIGHT_BG))
            else:
                line = f"  {SUBTLE}{shortcut}{RESET} {TEXT}{usage_padded}{RESET}"
                if desc_str:
                    line += f"  {SUBTLE}{desc_str}{RESET}"
                rows.append(line)
            flat_index += 1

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


def __getattr__(name: str) -> Any:
    # These values change when the terminal size cache is refreshed.
    if name in {"_ts_cache", "_ts_cache_time"}:
        from . import text_layout

        return getattr(text_layout, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(globals().keys() | {"_ts_cache", "_ts_cache_time"})
