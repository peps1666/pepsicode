"""Render terminal permission prompts and compute their scroll bounds."""

from __future__ import annotations

from typing import Any

from .diff_render import colorize_unified_diff_block
from .text_layout import paint_row, truncate_plain, wrap_panel_body_line
from .theme import (
    BOLD,
    BORDER_ACTIVE,
    BRAND_LIME,
    BRIGHT_WHITE,
    BRIGHT_YELLOW,
    DIM,
    HIGHLIGHT_BG,
    PLAN_ACCENT,
    RESET,
    SUBTLE,
    TEXT,
    YELLOW,
)


def _looks_like_diff_block(detail: str) -> bool:
    """Check if a detail string looks like a unified diff block."""
    return "\n" in detail and ("--- a/" in detail or "+++ b/" in detail or "@@ " in detail)


def colorize_edit_permission_details(details: list[str]) -> list[str]:
    """Colorize diff blocks in permission details."""
    return [colorize_unified_diff_block(d) if _looks_like_diff_block(d) else d for d in details]


_AUTO_EXPAND_PERMISSION_KINDS = frozenset({"command", "plan"})


def get_permission_prompt_max_scroll_offset(request: dict[str, Any], expanded: bool = False) -> int:
    """Calculate max scroll offset for permission details."""
    from . import chrome

    if not expanded and request.get("kind") not in _AUTO_EXPAND_PERMISSION_KINDS:
        return 0
    flat = _permission_detail_lines(request)
    _, rows = chrome._cached_terminal_size()
    max_visible = _permission_max_visible(request, rows)
    return max(0, len(flat) - max_visible)


def _permission_max_visible(request: dict[str, Any], rows: int) -> int:
    return max(2, rows - len(request.get("choices", [])) - 10)


def _permission_detail_lines(request: dict[str, Any]) -> list[str]:
    from . import chrome

    details = list(request.get("details", []))
    if request.get("kind") == "command" and request.get("scope"):
        details.append(f"scope: {request['scope']}")
    flat = flatten_detail_lines(details)
    if request.get("kind") not in _AUTO_EXPAND_PERMISSION_KINDS:
        return flat
    width, _ = chrome._cached_terminal_size()
    box_width = max(8, width - 1)
    return [wrapped for line in flat for wrapped in wrap_panel_body_line(line, box_width)]


def flatten_detail_lines(details: list[str]) -> list[str]:
    """Flatten a list of detail strings (which may contain newlines) into individual lines."""
    result: list[str] = []
    for detail in details:
        result.extend(detail.split("\n"))
    return result


def slice_visible_details(
    flat_lines: list[str], scroll_offset: int, max_visible: int | None = None
) -> tuple[list[str], int]:
    """Return the visible slice of detail lines and total count."""
    from . import chrome

    if max_visible is None:
        _, rows = chrome._cached_terminal_size()
        max_visible = max(4, rows - 20)
    total = len(flat_lines)
    offset = max(0, min(scroll_offset, max(0, total - max_visible)))
    return flat_lines[offset : offset + max_visible], total


def render_permission_prompt(
    request: dict[str, Any],
    expanded: bool = False,
    scroll_offset: int = 0,
    selected_choice_index: int = 0,
    feedback_mode: bool = False,
    feedback_input: str = "",
) -> str:
    """Render permission prompt inside a crisp rounded card with keycap choices."""
    from . import chrome

    cols, rows = chrome._cached_terminal_size()
    width = max(8, cols - 1)
    content_w = max(4, width - 4) if width >= 10 else width
    is_command = request.get("kind") == "command"
    is_plan = request.get("kind") == "plan"
    auto_expand = is_command or is_plan
    border_color = YELLOW if is_command else PLAN_ACCENT if is_plan else BORDER_ACTIVE
    title_color = YELLOW if is_command else PLAN_ACCENT if is_plan else chrome.ACCENT

    lines: list[str] = []
    if feedback_mode:
        lines.extend(
            [
                f"{BRIGHT_YELLOW}{BOLD}{chrome.ICON_PROMPT} Provide reason for rejection:{RESET}",
                f"  {BRAND_LIME}{chrome.ICON_PROMPT}{RESET} {feedback_input}_",
                "",
                f"{SUBTLE}  Enter send · Esc cancel{RESET}",
            ]
        )
        footer_hint = f"{SUBTLE}Enter 发送 · Esc 取消{RESET}"
    else:
        summary = request.get("summary", "Permission Request")
        lines.extend([f"{BRIGHT_WHITE}{BOLD}{summary}{RESET}", chrome.render_divider(content_w)])
        details = request.get("details", [])
        if details:
            flat = _permission_detail_lines(request)
            if not expanded and not auto_expand:
                lines.append(
                    f"{SUBTLE}  {chrome.ICON_ARROW} {len(flat)} lines hidden · {RESET}{DIM}press 'v' or Ctrl+O to expand{RESET}"
                )
            else:
                colorized = colorize_edit_permission_details(flat)
                visible, total = slice_visible_details(colorized, scroll_offset, _permission_max_visible(request, rows))
                lines.extend(visible)
                if total > len(visible):
                    lines.append(f"{SUBTLE}  ─── scroll {scroll_offset + 1}/{total} (Wheel / PgUp / PgDn) ───{RESET}")
            lines.append("")
        for i, choice in enumerate(request.get("choices", [])):
            label = choice.get("label", "")
            key = choice.get("key", "")
            if i == selected_choice_index:
                row_txt = f"{chrome.ACCENT}{BOLD}{chrome.ICON_ARROW}{RESET} {chrome.ACCENT}[{key}]{RESET} {BRIGHT_WHITE}{BOLD}{label}{RESET}"
                lines.append(paint_row(truncate_plain(row_txt, content_w), content_w, HIGHLIGHT_BG))
            else:
                lines.append(f"  {SUBTLE}[{key}]{RESET} {TEXT}{label}{RESET}")
        footer_hint = (
            f"{SUBTLE}↑/↓ 选择 · Enter 确认 · PgUp/PgDn/滚轮翻页{RESET}"
            if auto_expand
            else f"{SUBTLE}↑/↓ 选择 · Enter 确认 · v/Ctrl+O 详情{RESET}"
        )

    wrapped_lines: list[str] = []
    for line in lines:
        if HIGHLIGHT_BG and HIGHLIGHT_BG in line:
            wrapped_lines.append(line)
        else:
            wrapped_lines.extend(wrap_panel_body_line(line, max(8, width)))

    right_tag = (
        f"{YELLOW}Command{RESET}"
        if is_command
        else f"{PLAN_ACCENT}Plan{RESET}"
        if is_plan
        else f"{SUBTLE}Permission{RESET}"
    )
    boxed = chrome.render_box(
        wrapped_lines,
        width,
        title=f"{title_color}◆ {BOLD}Action Required{RESET}",
        right_title=right_tag,
        footer=footer_hint,
        border_color=border_color,
    )
    return "\n".join(boxed)
