"""Shared terminal palette, with plain output for pipes and dumb terminals."""

from __future__ import annotations

import os
import sys

_STYLES_ENABLED = os.environ.get("TERM") != "dumb" and (
    sys.stdout.isatty() or os.environ.get("CLICOLOR_FORCE", "0") not in ("", "0")
)
_COLORS_ENABLED = _STYLES_ENABLED and "NO_COLOR" not in os.environ


def _sgr(code: str, *, color: bool = False) -> str:
    return f"\x1b[{code}m" if (_COLORS_ENABLED if color else _STYLES_ENABLED) else ""


RESET, DIM, BOLD, REVERSE, ITALIC = (_sgr(c) for c in ("0", "2", "1", "7", "3"))
CYAN, GREEN, YELLOW, RED, MAGENTA = (_sgr(c, color=True) for c in ("36", "32", "33", "31", "35"))
BRIGHT_RED, BRIGHT_CYAN, BRIGHT_YELLOW, BRIGHT_WHITE = (_sgr(c, color=True) for c in ("91", "96", "93", "97"))
BRAND_LIME = _sgr("38;5;155", color=True)
BRAND_LIME_DIM = _sgr("38;5;113", color=True)
ACCENT = BORDER_ACTIVE = HEADING_ACCENT = BRAND_LIME
QUOTE_BAR = BRAND_LIME_DIM
PLAN_ACCENT = _sgr("38;5;81", color=True)
TEXT, TEXT_FAINT = _sgr("38;5;252", color=True), _sgr("38;5;240", color=True)
BORDER, BORDER_DIM, SUBTLE = (_sgr(c, color=True) for c in ("38;5;239", "38;5;236", "38;5;245"))
SURFACE_BG = CODE_BG = _sgr("48;5;235", color=True)
USER_BG = _sgr("48;5;236", color=True)
PROGRESS_TRACK_BG = _sgr("48;5;237", color=True)
HIGHLIGHT_BG = _sgr("48;5;238", color=True)
DIFF_ADD_BG, DIFF_DEL_BG = _sgr("48;5;22", color=True), _sgr("48;5;52", color=True)
CODE_FG = _sgr("38;5;117", color=True)
