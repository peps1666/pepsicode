"""Terminal unified diff coloring and word-level emphasis."""

from __future__ import annotations

from .theme import BOLD, BRIGHT_RED, CYAN, DIFF_ADD_BG, DIFF_DEL_BG, DIM, GREEN, RED, RESET, REVERSE, SUBTLE


def compute_changed_ranges(removed: str, added: str) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    if not removed or not added:
        return None, None
    p = 0
    while p < len(removed) and p < len(added) and removed[p] == added[p]:
        p += 1
    s = 0
    while s < (len(removed) - p) and s < (len(added) - p) and removed[-(s + 1)] == added[-(s + 1)]:
        s += 1
    rem_end, add_end = len(removed) - s, len(added) - s
    return ((p, rem_end) if p < rem_end else None), ((p, add_end) if p < add_end else None)


def apply_word_emphasis(content: str, color: str, emphasis_range: tuple[int, int] | None = None, bg: str = "") -> str:
    if not emphasis_range:
        return f"{bg}{color}{content}{RESET}"
    s, e = emphasis_range
    return f"{bg}{color}{content[:s]}{BOLD}{REVERSE}{content[s:e]}{RESET}{bg}{color}{content[e:]}{RESET}"


def _style_diff_lines(lines: list[str], *, inline_background: bool) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    removed_prefix = (DIFF_DEL_BG if inline_background else "") + RED
    added_prefix = (DIFF_ADD_BG if inline_background else "") + GREEN
    paired_remove, paired_add = removed_prefix + "-" + RESET, added_prefix + "+" + RESET
    count, i = len(lines), 0
    while i < count:
        line = lines[i]
        if line.startswith(("--- ", "+++ ", "@@ ")):
            rows.append((f"{CYAN}{line}{RESET}", ""))
        elif line.startswith("-"):
            removals: list[str] = []
            additions: list[str] = []
            while i < count and lines[i].startswith("-") and (inline_background or not lines[i].startswith("--- ")):
                removals.append(lines[i][1:])
                i += 1
            while i < count and lines[i].startswith("+") and (inline_background or not lines[i].startswith("+++ ")):
                additions.append(lines[i][1:])
                i += 1
            paired = min(len(removals), len(additions))
            for removed, added in zip(removals, additions):
                rem_r, add_r = compute_changed_ranges(removed, added)
                rows.append((paired_remove + apply_word_emphasis(removed, RED, rem_r, DIFF_DEL_BG), DIFF_DEL_BG))
                rows.append((paired_add + apply_word_emphasis(added, GREEN, add_r, DIFF_ADD_BG), DIFF_ADD_BG))
            rows.extend((f"{removed_prefix}-{r}{RESET}", DIFF_DEL_BG) for r in removals[paired:])
            rows.extend((f"{added_prefix}+{a}{RESET}", DIFF_ADD_BG) for a in additions[paired:])
            continue
        elif line.startswith("+"):
            rows.append((f"{added_prefix}{line}{RESET}", DIFF_ADD_BG))
        elif inline_background:
            rows.append((f"{DIM}{line}{RESET}", ""))
        else:
            color = BRIGHT_RED if line.lstrip().startswith(("ERROR:", "Error:", "error:")) else SUBTLE
            rows.append((f"{color}{line}{RESET}", ""))
        i += 1
    return rows


def style_diff_lines(raw_lines: list[str]) -> list[tuple[str, str]]:
    return _style_diff_lines(raw_lines, inline_background=False)


def colorize_unified_diff_block(block: str) -> str:
    return "\n".join(row for row, _ in _style_diff_lines(block.splitlines(), inline_background=True))
