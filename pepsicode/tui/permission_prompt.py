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

_AUTO_EXPAND_PERMISSION_KINDS = frozenset({"command", "plan"})


def _permission_max_visible(request: dict[str, Any], rows: int) -> int:
    return max(2, rows - len(request.get("choices", [])) - 10)


def _permission_detail_lines(request: dict[str, Any]) -> list[str]:
    from . import chrome

    details = list(request.get("details", []))
    if request.get("kind") == "command" and request.get("scope"):
        details.append(f"scope: {request['scope']}")
    flat = [line for d in details for line in d.split("\n")]
    if request.get("kind") not in _AUTO_EXPAND_PERMISSION_KINDS:
        return flat
    box_w = max(8, chrome._cached_terminal_size()[0] - 1)
    return [wrapped for line in flat for wrapped in wrap_panel_body_line(line, box_w)]


def get_permission_prompt_max_scroll_offset(request: dict[str, Any], expanded: bool = False) -> int:
    from . import chrome

    if not expanded and request.get("kind") not in _AUTO_EXPAND_PERMISSION_KINDS:
        return 0
    return max(
        0, len(_permission_detail_lines(request)) - _permission_max_visible(request, chrome._cached_terminal_size()[1])
    )


def render_permission_prompt(
    request: dict[str, Any],
    expanded: bool = False,
    scroll_offset: int = 0,
    selected_choice_index: int = 0,
    feedback_mode: bool = False,
    feedback_input: str = "",
) -> str:
    from . import chrome

    cols, rows = chrome._cached_terminal_size()
    width = max(8, cols - 1)
    content_w = max(4, width - 4) if width >= 10 else width
    kind = request.get("kind")
    is_command, is_plan = kind == "command", kind == "plan"
    auto_expand = is_command or is_plan
    border_color = YELLOW if is_command else PLAN_ACCENT if is_plan else BORDER_ACTIVE
    title_color = YELLOW if is_command else PLAN_ACCENT if is_plan else chrome.ACCENT
    if feedback_mode:
        lines = [
            f"{BRIGHT_YELLOW}{BOLD}{chrome.ICON_PROMPT} Provide reason for rejection:{RESET}",
            f"  {BRAND_LIME}{chrome.ICON_PROMPT}{RESET} {feedback_input}_",
            "",
            f"{SUBTLE}  Enter send · Esc cancel{RESET}",
        ]
        footer_hint = f"{SUBTLE}Enter 发送 · Esc 取消{RESET}"
    else:
        lines = [
            f"{BRIGHT_WHITE}{BOLD}{request.get('summary', 'Permission Request')}{RESET}",
            chrome.render_divider(content_w),
        ]
        if request.get("details"):
            flat = _permission_detail_lines(request)
            if not expanded and not auto_expand:
                lines.append(
                    f"{SUBTLE}  {chrome.ICON_ARROW} {len(flat)} lines hidden · {RESET}{DIM}press 'v' or Ctrl+O to expand{RESET}"
                )
            else:
                colorized = [
                    colorize_unified_diff_block(d)
                    if "\n" in d and ("--- a/" in d or "+++ b/" in d or "@@ " in d)
                    else d
                    for d in flat
                ]
                max_vis = _permission_max_visible(request, rows)
                total = len(colorized)
                off = max(0, min(scroll_offset, max(0, total - max_vis)))
                visible = colorized[off : off + max_vis]
                lines.extend(visible)
                if total > len(visible):
                    lines.append(f"{SUBTLE}  ─── scroll {scroll_offset + 1}/{total} (Wheel / PgUp / PgDn) ───{RESET}")
            lines.append("")
        for i, choice in enumerate(request.get("choices", [])):
            label, key = choice.get("label", ""), choice.get("key", "")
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
    wrapped = [
        w
        for line in lines
        for w in ([line] if HIGHLIGHT_BG and HIGHLIGHT_BG in line else wrap_panel_body_line(line, max(8, width)))
    ]
    right_tag = (
        f"{YELLOW}Command{RESET}"
        if is_command
        else f"{PLAN_ACCENT}Plan{RESET}"
        if is_plan
        else f"{SUBTLE}Permission{RESET}"
    )
    return "\n".join(
        chrome.render_box(
            wrapped,
            width,
            title=f"{title_color}◆ {BOLD}Action Required{RESET}",
            right_title=right_tag,
            footer=footer_hint,
            border_color=border_color,
        )
    )
