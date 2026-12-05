"""Bounded, passive Todo + Agent status view for the terminal's right-hand pane."""

from pepsicode.agents.status import assignment_summary, display_text, report_summary, stage_label
from pepsicode.tui.chrome import (
    ACCENT,
    BOLD,
    BRAND_LIME,
    BRIGHT_RED,
    BRIGHT_WHITE,
    GREEN,
    RESET,
    SUBTLE,
    TEXT,
    TEXT_FAINT,
    YELLOW,
    render_divider,
    truncate_plain,
    wrap_text,
)


def panel_width(cols: int, height: int) -> int:
    # Keep at least 70 columns for the conversation, including the separator.
    return min(44, cols // 3) if cols >= 110 and height >= 10 else 0


def _agent_status_badge(row: dict) -> tuple[str, str]:
    stage = row["stage"]
    if stage == "failed":
        return BRIGHT_RED, "✖"
    if stage in {"budget_exhausted", "waiting_user", "waiting_approval"}:
        return YELLOW, "●"
    if row["ended_at"] is None and not row["historical"] and stage not in {"queued", "recovery_pending"}:
        return BRAND_LIME, "●"
    if stage == "completed":
        return GREEN, "✓"
    return SUBTLE, "·"


def _todo_status_badge(status: str) -> tuple[str, str]:
    if status == "completed":
        return BRAND_LIME, "✓"
    if status == "in_progress":
        return YELLOW, "▸"
    return SUBTLE, "○"


def _render_todo_section(todos: list[dict], width: int, max_rows: int) -> list[str]:
    if not todos or max_rows < 2:
        return []
    done = sum(1 for item in todos if item.get("status") == "completed")
    in_progress = sum(1 for item in todos if item.get("status") == "in_progress")
    summary = f"{BRAND_LIME}{done}/{len(todos)} 完成{RESET}"
    if in_progress:
        summary += f" {TEXT_FAINT}·{RESET} {YELLOW}{in_progress} 进行中{RESET}"
    lines = [f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}Todo{RESET}  {summary}"]
    available_items = max(1, max_rows - 1)
    hidden = max(0, len(todos) - available_items)
    shown_limit = available_items - 1 if hidden > 0 and available_items >= 2 else available_items
    for item in todos[:shown_limit]:
        status = str(item.get("status", "pending"))
        color, icon = _todo_status_badge(status)
        content = display_text(str(item.get("content", "")).strip() or "（未命名任务）")
        text_style = SUBTLE if status == "completed" else BRIGHT_WHITE if status == "in_progress" else TEXT
        lines.append(truncate_plain(f"{color}{icon}{RESET} {text_style}{content}{RESET}", width))
    if hidden > 0 and len(lines) < max_rows:
        remaining = len(todos) - shown_limit
        lines.append(f"{TEXT_FAINT}… 另有 {remaining} 项（/tasks 查看）{RESET}")
    return lines[:max_rows]


def render_agent_panel(
    view: dict | None,
    width: int,
    height: int,
    offset: int = 0,
    *,
    todos: list[dict] | None = None,
) -> tuple[list[str], dict]:
    records = view["records"] if view else []
    persistence_error = view["persistence_error"] if view else None
    todo_items = list(todos or [])
    has_agents = bool(records or persistence_error)
    actions: dict = {}

    if not todo_items and not has_agents:
        lines = [
            f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}侧边栏{RESET}",
            f"{TEXT_FAINT}Todo 与子 Agent 状态{RESET}",
        ]
        if height >= 10:
            lines.append(render_divider(width))
        lines.append(f"{SUBTLE}暂无 Todo 或子 Agent{RESET}")
        lines = lines[: max(0, height - 1)]
        lines += [""] * max(0, height - 1 - len(lines))
        lines.append(f"{TEXT_FAINT}Ctrl+B 收起面板 · /panel auto{RESET}")
        return [truncate_plain(line, width) for line in lines[:height]], actions

    lines: list[str] = []
    if todo_items:
        todo_budget = min(len(todo_items) + 1, max(3, height // 2 - 1)) if has_agents else max(2, height - 2)
        lines.extend(_render_todo_section(todo_items, width, todo_budget))
        if has_agents and len(lines) < height - 4:
            lines.append(render_divider(width))

    shown = 0
    if has_agents:
        offset = min(max(0, offset), max(0, len(records) - 1))
        active = sum(
            row["ended_at"] is None and not row["historical"] and row["stage"] not in {"queued", "recovery_pending"}
            for row in records
        )
        active_text = f"{BRAND_LIME}● {active} 个执行中{RESET}" if active else f"{SUBTLE}0 个执行中{RESET}"
        lines.append(f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}子 Agent{RESET}  {active_text}")
        if not todo_items:
            lines.append(f"{TEXT_FAINT}自动更新 · 点击名称查看详情{RESET}")
        if height >= 10 and len(lines) < height - 2:
            lines.append(render_divider(width))
        if persistence_error and len(lines) < height - 1:
            lines.append(f"{YELLOW}保存失败：{display_text(persistence_error)}{RESET}")
        for row in records[offset:]:
            available = height - 2 - len(lines)
            if available < 4:
                break
            actions[len(lines)] = ("detail", row["trace_id"])
            title = f"{row['name']} · {row['trace_id'][:8]}"
            color, icon = _agent_status_badge(row)
            block = [
                f"{color}{icon}{RESET} {BRIGHT_WHITE}{BOLD}{display_text(title)}{RESET}",
                f"  {color}{stage_label(row)}{RESET} {TEXT_FAINT}·{RESET} {SUBTLE}{round(row['elapsed_seconds'])}秒{RESET}"
                + (f" {TEXT_FAINT}· 历史{RESET}" if row["historical"] else ""),
                *[
                    f"  {TEXT}{line}{RESET}"
                    for line in wrap_text(assignment_summary(row["task"]), max(4, width - 2)).splitlines()[:2]
                ],
            ]
            questions = [q for q in row["questions"] if q["actionable"]]
            if questions:
                block.append(f"  {YELLOW}待回复：{display_text(questions[0]['question'])}{RESET}")
            if row["activities"]:
                block.append(f"  {SUBTLE}当前：{display_text(row['activities'][-1]['summary'])}{RESET}")
            summary = report_summary(row)
            if summary:
                block.append(f"  {TEXT}报告：{summary}{RESET}")
            elif row["end_reason"] and row["stage"] not in {"completed", "budget_exhausted"}:
                block.append(f"  {YELLOW}原因：{display_text(row['end_reason'])}{RESET}")
            proof = row["acceptance"]
            if proof["total"]:
                block.append(f"  {SUBTLE}父任务验收 {proof['passed']}/{proof['total']}{RESET}")
            lines.extend(block[:available])
            if len(lines) < height - 2:
                lines.append(render_divider(width))
            else:
                lines.append("")
            shown += 1

    lines = lines[: max(0, height - 1)]
    lines += [""] * max(0, height - 1 - len(lines))
    if has_agents and offset + shown < len(records):
        lines.append(f"{ACCENT}下一页 ›{RESET}  {SUBTLE}· {offset + 1}–{offset + shown}/{len(records)}{RESET}")
        actions[height - 1] = ("page", offset + shown)
    elif has_agents and offset:
        lines.append(f"{ACCENT}回到最新执行 ↑{RESET}")
        actions[height - 1] = ("page", 0)
    else:
        lines.append(f"{TEXT_FAINT}Ctrl+B 收起面板{RESET}")
    return [truncate_plain(line, width) for line in lines[:height]], actions


def render_agent_strip(
    view: dict | None,
    width: int,
    *,
    todos: list[dict] | None = None,
) -> list[str]:
    """Narrow terminals still show updates without a slash command."""
    records = view["records"] if view else []
    persistence_error = view["persistence_error"] if view else None
    todo_items = list(todos or [])
    lines: list[str] = []

    if todo_items:
        done = sum(1 for item in todo_items if item.get("status") == "completed")
        current = next(
            (item for item in todo_items if item.get("status") == "in_progress"),
            next((item for item in todo_items if item.get("status") != "completed"), todo_items[-1]),
        )
        current_txt = display_text(str(current.get("content", "")).strip())
        lines.append(
            f"{BRAND_LIME}◆{RESET} {BOLD}Todo{RESET} {TEXT_FAINT}·{RESET} {BRAND_LIME}{done}/{len(todo_items)}{RESET}"
            + (f" {TEXT_FAINT}·{RESET} {SUBTLE}{current_txt}{RESET}" if current_txt else "")
        )

    if records or persistence_error:
        parts = [f"{TEXT}{row['name']}{RESET} {SUBTLE}{stage_label(row)}{RESET}" for row in records[:2]]
        lines.append(
            f"{BRAND_LIME}◆{RESET} {BOLD}子 Agent{RESET} {TEXT_FAINT}·{RESET} " + f" {TEXT_FAINT}/{RESET} ".join(parts)
        )
        if persistence_error:
            lines.append(f"{YELLOW}状态保存失败：{display_text(persistence_error)}{RESET}")
        elif records and not todo_items:
            row = records[0]
            questions = [q for q in row["questions"] if q["actionable"]]
            detail = (
                f"{YELLOW}待回复：{display_text(questions[0]['question'])}{RESET}"
                if questions
                else f"{SUBTLE}{display_text(row['activities'][-1]['summary'])}{RESET}"
                if row["activities"]
                else f"{SUBTLE}{report_summary(row) or assignment_summary(row['task'])}{RESET}"
            )
            lines.append(detail)

    return ["  " + truncate_plain(line, max(1, width - 4)) for line in lines]
