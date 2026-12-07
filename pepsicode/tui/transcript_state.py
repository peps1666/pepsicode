"""Tool transcript entries, scrolling and selection offsets."""

from __future__ import annotations

import os
import random
from typing import Any, Literal

from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext
from pepsicode.tui.chrome import get_permission_prompt_max_scroll_offset
from pepsicode.tui.state_helpers import ScreenState, TtyAppArgs, _get_visible_commands
from pepsicode.tui.transcript import get_transcript_max_scroll_offset
from pepsicode.tui.types import TranscriptEntry
from pepsicode.workspace import resolve_tool_path


def _mark_running_tools_as_error(state: ScreenState, message: str) -> None:
    """Mark all currently running tools as failed with the given error message.

    This is used when a turn ends unexpectedly while tools are still running.
    """
    for entry in state.transcript:
        if entry.kind == "tool" and entry.status == "running":
            entry.status = "error"
            entry.body = message
            entry.collapsed = False
            entry.collapsedSummary = None
            entry.collapsePhase = None
            state.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
    if any(e.kind == "tool" and e.status == "error" for e in state.transcript):
        state.active_tool = None


def _update_tool_entry(
    state: ScreenState,
    entry_id: int,
    status: Literal["running", "success", "error"],
    body: str,
) -> None:
    """Update a tool entry's status and output body.

    Automatically un-collapses the entry so the new content is visible.
    """
    for entry in state.transcript:
        if entry.id == entry_id and entry.kind == "tool":
            entry.status = status
            entry.body = body
            entry.collapsed = False
            entry.collapsedSummary = None
            entry.collapsePhase = None
            return


def _set_tool_entry_collapse_phase(state: ScreenState, entry_id: int, phase: Literal[1, 2, 3]) -> None:
    """Set the collapse animation phase for a tool entry."""
    for entry in state.transcript:
        if entry.id == entry_id and entry.kind == "tool" and entry.status != "running":
            entry.collapsePhase = phase
            return


def _collapse_tool_entry(state: ScreenState, entry_id: int, summary: str) -> None:
    """Collapse a tool entry to show only a summary line.

    Used for completed tools to reduce visual clutter in the transcript.
    """
    for entry in state.transcript:
        if entry.id == entry_id and entry.kind == "tool" and entry.status != "running":
            entry.collapsePhase = None
            entry.collapsed = True
            entry.collapsedSummary = summary
            return


def _get_running_tool_entries(state: ScreenState) -> list[TranscriptEntry]:
    """Get all transcript entries that are still in 'running' status."""
    return [e for e in state.transcript if e.kind == "tool" and e.status == "running"]


def _finalize_dangling_running_tools(state: ScreenState) -> None:
    """Mark all running tools as errors when a turn ends unexpectedly.

    This happens when the model stops responding but tools are still active,
    indicating a potential sync issue or background process.
    """
    running = _get_running_tool_entries(state)
    if running:
        error_message = (
            f"{running[0].body}\n\n"
            "ERROR: Tool did not report a final result before the turn ended. "
            "This usually means the command kept running in the background "
            "or the tool lifecycle got out of sync."
        )
        _mark_running_tools_as_error(state, error_message)
        state.status = f"Previous turn ended with {len(running)} unfinished tool call(s)."


def _summarize_collapsed_tool_body(output: str) -> str:
    line = next(
        (line.strip() for line in output.split("\n") if line.strip()),
        "output collapsed",
    )
    return line[:140] + "..." if len(line) > 140 else line


def _finish_tool_entry(
    state: ScreenState, entry_id: int, status: Literal["running", "success", "error"], body: str
) -> None:
    """Store successful output collapsed, keeping failures visible.

    Called from the agent thread while the UI thread renders. Collapsing
    before the status/body change means no frame ever shows the full output
    for an instant and then shrinks it, which made the screen jump.
    """
    for entry in state.transcript:
        if entry.id == entry_id and entry.kind == "tool":
            entry.collapsedSummary = _summarize_collapsed_tool_body(body) if status == "success" else None
            entry.collapsePhase = None
            entry.collapsed = status == "success"
            entry.body = body
            entry.status = status
            return


def _get_contextual_help(state: ScreenState, args: TtyAppArgs) -> str | None:
    """Return a contextual help hint relevant to the current screen state."""
    # Idle state - show a random quick tip
    if not state.is_busy and not state.pending_approval:
        tips = [
            "💡 Tip: Use /skills to see available workflows",
            "💡 Tip: Try 'analyze this project' to get started",
            "💡 Tip: Use Tab to autocomplete commands",
            "💡 Tip: Type /help for all commands",
            "💡 Tip: Use Ctrl+R to search history",
        ]
        return random.choice(tips)

    # Tool running - show a cancel hint
    if state.is_busy and state.active_tool:
        return f"⏳ Running {state.active_tool}... Press Ctrl+C to cancel"

    # Permission approval pending
    if state.pending_approval:
        return "🔒 Permission required. Use arrow keys and Enter to choose"

    return None


# ---------------------------------------------------------------------------
# Tool summarization
# ---------------------------------------------------------------------------


def _truncate_for_display(text: str, max_len: int = 180) -> str:
    return text[:max_len] + "..." if len(text) > max_len else text


def _summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return _truncate_for_display(" ".join(tool_input.split()).strip())

    if isinstance(tool_input, dict):
        path = str(tool_input.get("path", "")).strip()
        path_part = f" path={path}" if path else ""

        if tool_name == "patch_file":
            replacements = tool_input.get("replacements")
            count = len(replacements) if isinstance(replacements, list) else 0
            return f"patch_file{path_part} replacements={count}"
        if tool_name == "edit_file":
            return f"edit_file{path_part}"
        if tool_name == "read_file":
            extras: list[str] = []
            if tool_input.get("offset") is not None:
                extras.append(f"offset={tool_input['offset']}")
            if tool_input.get("limit") is not None:
                extras.append(f"limit={tool_input['limit']}")
            return f"read_file{path_part}{' ' + ' '.join(extras) if extras else ''}"
        if tool_name == "run_command":
            cmd = str(tool_input.get("command", "")).strip()
            args = tool_input.get("args")
            if isinstance(args, list):
                cmd = " ".join([cmd, *(str(arg) for arg in args)]).strip()
            return f"run_command{' ' + _truncate_for_display(cmd, 120) if cmd else ''}"
        if path:
            return f"{tool_name}{path_part}"

    try:
        return _truncate_for_display(str(tool_input))
    except Exception:
        return _truncate_for_display(repr(tool_input))


def _is_file_edit_tool(tool_name: str) -> bool:
    return tool_name in ("edit_file", "patch_file", "modify_file", "write_file")


def _extract_path_from_tool_input(tool_input: Any) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    value = tool_input.get("path")
    return value if isinstance(value, str) and value.strip() else None


# ---------------------------------------------------------------------------
# Scroll / history / slash
# ---------------------------------------------------------------------------


_HEADER_LINES_ESTIMATE = 10  # banner panel: top/title/divider + 5 body lines + bottom
_PROMPT_LINES_ESTIMATE = 7  # prompt panel: top border + title + divider + 3 body + bottom border
_FOOTER_LINES = 2  # status line plus optional contextual help
_GAPS = 4
_TRANSCRIPT_FRAME_LINES = 4  # top/bottom border + title + empty


def _get_transcript_body_lines(args: TtyAppArgs, state: ScreenState) -> int:
    from pepsicode.tui import app

    _, rows = app._get_terminal_size()
    rows = max(12, rows)
    # Use cached estimates instead of re-rendering header/prompt just to count lines
    chrome_overhead = _HEADER_LINES_ESTIMATE + _PROMPT_LINES_ESTIMATE + _FOOTER_LINES + _GAPS + _TRANSCRIPT_FRAME_LINES
    return max(1, rows - chrome_overhead)


def _get_stream_max_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    """Compute max scroll offset using the stream renderer's actual line counts."""
    from pepsicode.tui import app

    if state.transcript_view_height > 0:
        return max(0, state.transcript_total_lines - state.transcript_view_height)
    _, rows = app._get_terminal_size()
    rows = max(10, rows)
    # Reserve space for input (2 lines), slash menu if visible, separator, footer
    input_height = 2
    visible_commands = _get_visible_commands(state.input, args.cwd)
    if visible_commands and state.input:
        input_height += len(visible_commands) + 3
    reserved = input_height + 3
    transcript_height = max(1, rows - reserved)
    return max(0, state.transcript_total_lines - transcript_height)


def _get_max_transcript_scroll_offset(args: TtyAppArgs, state: ScreenState) -> int:
    return get_transcript_max_scroll_offset(state.transcript, _get_transcript_body_lines(args, state))


def _scroll_transcript_by(args: TtyAppArgs, state: ScreenState, delta: int) -> bool:
    from pepsicode.tui import app

    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = app._get_stream_max_scroll_offset(args, state)
    next_offset = max(0, min(max_offset, state.transcript_scroll_offset + delta))
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = state.transcript_scroll_offset > 0
    return True


def _jump_transcript_to_edge(args: TtyAppArgs, state: ScreenState, target: str) -> bool:
    from pepsicode.tui import app

    if os.environ.get("pepsicode_LEGACY_TUI") == "1":
        max_offset = _get_max_transcript_scroll_offset(args, state)
    else:
        max_offset = app._get_stream_max_scroll_offset(args, state)
    next_offset = max_offset if target == "top" else 0
    if next_offset == state.transcript_scroll_offset:
        return False
    state.transcript_scroll_offset = next_offset
    state.user_scrolled_away = target == "top"
    return True


def _reset_scroll_if_needed(state: ScreenState) -> None:
    """Reset scroll to bottom only if user has not manually scrolled away."""
    if not state.user_scrolled_away:
        state.transcript_scroll_offset = 0


def _scroll_pending_approval_by(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or (not pending.details_expanded and pending.request.get("kind") not in {"command", "plan"}):
        return False
    max_offset = get_permission_prompt_max_scroll_offset(pending.request, expanded=True)
    next_offset = max(0, min(max_offset, pending.details_scroll_offset + delta))
    if next_offset == pending.details_scroll_offset:
        return False
    pending.details_scroll_offset = next_offset
    return True


def _toggle_pending_approval_expand(state: ScreenState) -> bool:
    pending = state.pending_approval
    if not pending or not pending.request.get("details") or pending.request.get("kind") in {"command", "plan"}:
        return False
    pending.details_expanded = not pending.details_expanded
    pending.details_scroll_offset = 0
    return True


def _move_pending_approval_selection(state: ScreenState, delta: int) -> bool:
    pending = state.pending_approval
    if not pending or pending.feedback_mode:
        return False
    total = len(pending.request.get("choices", []))
    if total <= 0:
        return False
    pending.selected_choice_index = (pending.selected_choice_index + delta + total) % total
    return True


def summarize_tool_input(tool_name: str, tool_input: Any) -> str:
    """Generate a human-readable summary of tool input.

    Public wrapper around _summarize_tool_input for external callers.

    Args:
        tool_name: Name of the tool being called
        tool_input: Input dictionary passed to the tool

    Returns:
        Human-readable summary string for display in transcript
    """
    return _summarize_tool_input(tool_name, tool_input)


def summarize_tool_output(tool_name: str, output: str) -> str:
    """Summarize tool output for collapsed display.

    Picks the first meaningful line and truncates to 140 characters.

    Args:
        tool_name: Name of the tool (unused but kept for API consistency)
        output: Full tool output string

    Returns:
        Truncated summary suitable for collapsed tool display
    """
    return _summarize_collapsed_tool_body(output)


def _format_history(entries: list[str], limit: int = 20) -> str:
    """Format recent history entries with 1-based numbers."""
    start = max(0, len(entries) - limit)
    return "\n".join(f"{start + i + 1}. {entry}" for i, entry in enumerate(entries[start:]))


def _save_transcript(state_obj: Any, cwd: str, permissions: PermissionManager, output_path: str) -> str:
    """Save transcript entries to file. Returns the resolved path string."""
    from pepsicode.tui.transcript import format_transcript_text

    target = resolve_tool_path(ToolContext(cwd=cwd, permissions=permissions), output_path, "write")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(format_transcript_text(state_obj.transcript), encoding="utf-8")
    return str(target)


def _apply_tool_result_visual_state(
    entry: TranscriptEntry,
    tool_name: str,
    output: str,
    is_error: bool,
) -> None:
    """Apply tool result visual state to a transcript entry."""
    entry.status = "error" if is_error else "success"
    entry.body = f"ERROR: {output}" if is_error else output
    if is_error:
        entry.collapsed = False
        entry.collapsedSummary = None
        entry.collapsePhase = None
    else:
        entry.collapsed = True
        entry.collapsedSummary = _summarize_collapsed_tool_body(output)
        entry.collapsePhase = 3


def _mark_unfinished_tools(state_obj: Any) -> int:
    """Mark running tool entries as errors and clean up state. Returns count of affected entries."""
    count = 0
    for entry in state_obj.transcript:
        if entry.kind == "tool" and entry.status == "running":
            entry.status = "error"
            entry.body = (
                f"{entry.body}\n\n"
                "ERROR: Tool did not report a final result before the turn ended. "
                "This usually means the command kept running in the background "
                "or the tool lifecycle got out of sync."
            )
            entry.collapsed = False
            entry.collapsedSummary = None
            entry.collapsePhase = None
            state_obj.recent_tools.append({"name": entry.toolName or "unknown", "status": "error"})
            count += 1
    if hasattr(state_obj, "pending_tool_runs"):
        state_obj.pending_tool_runs = {}
    state_obj.active_tool = None
    state_obj.active_tool_count = 0
    return count
