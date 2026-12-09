"""Terminal unified diff coloring and word-level emphasis."""

from __future__ import annotations

from .theme import BOLD, BRIGHT_RED, CYAN, DIFF_ADD_BG, DIFF_DEL_BG, DIM, GREEN, RED, RESET, REVERSE, SUBTLE


def classify_diff_line(line: str) -> str:
    """Returns 'meta'|'add'|'remove'|'context'."""
    if line.startswith(("+++", "---", "@@")):
        return "meta"
    if line.startswith("+"):
        return "add"
    if line.startswith("-"):
        return "remove"
    return "context"


def compute_changed_ranges(removed: str, added: str) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Word-level emphasis ranges for a removed/added line pair."""
    if not removed or not added:
        return None, None
    p = 0
    while p < len(removed) and p < len(added) and removed[p] == added[p]:
        p += 1
    s = 0
    while s < (len(removed) - p) and s < (len(added) - p) and removed[-(s + 1)] == added[-(s + 1)]:
        s += 1
    rem_end = len(removed) - s
    add_end = len(added) - s
    return (
        (p, rem_end) if p < rem_end else None,
        (p, add_end) if p < add_end else None,
    )


def compute_changed_range(removed: str, added: str) -> tuple[int, int] | None:
    """Word-level emphasis range for the added line."""
    return compute_changed_ranges(removed, added)[1]


def apply_word_emphasis(content: str, color: str, emphasis_range: tuple[int, int] | None = None, bg: str = "") -> str:
    """Apply color and word-level emphasis."""
    if not emphasis_range:
        return f"{bg}{color}{content}{RESET}"
    s, e = emphasis_range
    return f"{bg}{color}{content[:s]}{BOLD}{REVERSE}{content[s:e]}{RESET}{bg}{color}{content[e:]}{RESET}"


def _style_diff_lines(lines: list[str], *, inline_background: bool) -> tuple[list[str], list[tuple[str, str]]]:
    painted: list[str] = []
    styled: list[tuple[str, str]] = []
    removed_prefix = (DIFF_DEL_BG if inline_background else "") + RED
    added_prefix = (DIFF_ADD_BG if inline_background else "") + GREEN
    paired_remove = removed_prefix + "-" + RESET
    paired_add = added_prefix + "+" + RESET
    count = len(lines)
    i = 0
    while i < count:
        line = lines[i]
        bg = ""
        if line.startswith(("--- ", "+++ ", "@@ ")):
            row = f"{CYAN}{line}{RESET}"
        elif line.startswith("-"):
            removals: list[str] = []
            additions: list[str] = []
            # Permission previews keep adjacent file headers in the change run.
            # Tool output prints those headers as metadata.
            while i < count:
                change = lines[i]
                if not change.startswith("-") or (not inline_background and change.startswith("--- ")):
                    break
                removals.append(change[1:])
                i += 1
            while i < count:
                change = lines[i]
                if not change.startswith("+") or (not inline_background and change.startswith("+++ ")):
                    break
                additions.append(change[1:])
                i += 1
            paired = min(len(removals), len(additions))
            for removed, added in zip(removals, additions):
                rem_range, add_range = compute_changed_ranges(removed, added)
                removed_row = paired_remove + apply_word_emphasis(removed, RED, rem_range, DIFF_DEL_BG)
                added_row = paired_add + apply_word_emphasis(added, GREEN, add_range, DIFF_ADD_BG)
                if inline_background:
                    painted.extend((removed_row, added_row))
                else:
                    styled.extend(((removed_row, DIFF_DEL_BG), (added_row, DIFF_ADD_BG)))
            for removed in removals[paired:]:
                row = f"{removed_prefix}-{removed}{RESET}"
                if inline_background:
                    painted.append(row)
                else:
                    styled.append((row, DIFF_DEL_BG))
            for added in additions[paired:]:
                row = f"{added_prefix}+{added}{RESET}"
                if inline_background:
                    painted.append(row)
                else:
                    styled.append((row, DIFF_ADD_BG))
            continue
        elif line.startswith("+"):
            row = f"{added_prefix}{line}{RESET}"
            bg = DIFF_ADD_BG
        elif inline_background:
            row = f"{DIM}{line}{RESET}"
        else:
            color = BRIGHT_RED if line.lstrip().startswith(("ERROR:", "Error:", "error:")) else SUBTLE
            row = f"{color}{line}{RESET}"
        if inline_background:
            painted.append(row)
        else:
            styled.append((row, bg))
        i += 1
    return painted, styled


def style_diff_lines(raw_lines: list[str]) -> list[tuple[str, str]]:
    """Return styled lines and background styles for tool output."""
    _, styled = _style_diff_lines(raw_lines, inline_background=False)
    return styled


def colorize_unified_diff_block(block: str) -> str:
    """Render a permission diff with inline background tints and word emphasis."""
    painted, _ = _style_diff_lines(block.splitlines(), inline_background=True)
    return "\n".join(painted)
