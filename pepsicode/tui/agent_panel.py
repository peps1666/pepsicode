"""Bounded, passive Todo + Agent status view for the terminal's right-hand pane."""

from pepsicode.agents.status import assignment_summary, display_text, is_agent_active, report_summary, stage_label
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
    selected_trace_id: str | None = None,
    detail_view: dict | None = None,
    detail_scroll: int = 0,
) -> tuple[list[str], dict]:
    records = view["records"] if view else []
    if selected_trace_id and detail_view and height >= 6:
        row = next((item for item in detail_view["records"] if item["trace_id"] == selected_trace_id), None)
        if row is not None:
            return _render_agent_detail(row, width, height, detail_scroll)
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

    lines = []
    if todo_items:
        todo_budget = min(len(todo_items) + 1, max(3, height // 2 - 1)) if has_agents else max(2, height - 2)
        lines.extend(_render_todo_section(todo_items, width, todo_budget))
        if has_agents and len(lines) < height - 4:
            lines.append(render_divider(width))

    shown = 0
    if has_agents:
        offset = min(max(0, offset), max(0, len(records) - 1))
        active = sum(map(is_agent_active, records))
        active_text = f"{BRAND_LIME}● {active} 个执行中{RESET}" if active else f"{SUBTLE}0 个执行中{RESET}"
        lines.append(f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}子 Agent{RESET}  {active_text}")
        if not todo_items:
            lines.append(f"{TEXT_FAINT}自动更新 · 点击卡片查看详情{RESET}")
        if height >= 10 and len(lines) < height - 2:
            lines.append(render_divider(width))
        if persistence_error and len(lines) < height - 1:
            lines.append(f"{YELLOW}保存失败：{display_text(persistence_error)}{RESET}")
        for row in records[offset:]:
            available = height - 1 - len(lines)
            if available < 1:
                break
            title = f"{row['name']} · {row['trace_id'][:8]}"
            color, icon = _agent_status_badge(row)
            tokens = row["input_tokens"] + row["output_tokens"]
            token_summary = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
            block = [
                f"{color}{icon}{RESET} {BRIGHT_WHITE}{BOLD}{display_text(title)}{RESET}",
                f"  {color}{stage_label(row)}{RESET} {TEXT_FAINT}·{RESET} "
                f"{SUBTLE}{round(row['elapsed_seconds'])}秒 · {row['tool_call_count']} 工具 · {token_summary} tok{RESET}"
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
            for line in block[:available]:
                actions[len(lines)] = ("detail", row["trace_id"])
                lines.append(line)
            if len(lines) < height - 2:
                lines.append(render_divider(width))
            else:
                lines.append("")
            shown += 1

    lines = lines[: max(0, height - 1)]
    lines += [""] * max(0, height - 1 - len(lines))
    if shown and offset + shown < len(records):
        lines.append(f"{ACCENT}下一页 ›{RESET}  {SUBTLE}· {offset + 1}–{offset + shown}/{len(records)}{RESET}")
        actions[height - 1] = ("page", offset + shown)
    elif has_agents and offset:
        lines.append(f"{ACCENT}回到最新执行 ↑{RESET}")
        actions[height - 1] = ("page", 0)
    else:
        lines.append(f"{TEXT_FAINT}点击卡片查看详情 · Ctrl+B 收起{RESET}")
    return [truncate_plain(line, width) for line in lines[:height]], actions


def _render_agent_detail(row: dict, width: int, height: int, scroll: int) -> tuple[list[str], dict]:
    color, icon = _agent_status_badge(row)
    lines = [
        f"{ACCENT}‹ 返回列表{RESET}",
        f"{color}{icon}{RESET} {BOLD}{display_text(row['name'])}{RESET} · {row['trace_id'][:8]}",
        f"{color}{stage_label(row)}{RESET} · {round(row['elapsed_seconds'])}秒 · {row['tool_call_count']} 工具",
        f"Token 输入 {row['input_tokens']} / 输出 {row['output_tokens']}",
    ]
    body: list[str] = []

    def append_text(text: str) -> None:
        clean = "".join(char for char in text if char.isprintable() or char in "\n\t").expandtabs(4)
        body.extend(wrap_text(clean, max(1, width)).split("\n"))

    proof = row["acceptance"]
    if proof["total"]:
        append_text(f"父任务验收 {proof['passed']}/{proof['total']}")
    if row["activities"]:
        body.append(f"{BOLD}当前实时活动{RESET}")
        for activity in row["activities"]:
            tool = activity.get("tool")
            append_text(f"{tool} · {activity['summary']}" if tool else activity["summary"])
            if activity.get("input_preview"):
                append_text(activity["input_preview"])
    for question in row["questions"]:
        if question["actionable"]:
            body.append(f"{YELLOW}待回复问题{RESET}")
            append_text(question["question"])
            append_text(f"/answer {question['id']} <内容>")
    body.append(f"{BOLD}任务目标{RESET}")
    append_text(row["task"])
    if row["recent_tools"]:
        body.append(f"{BOLD}最近工具调用{RESET}")
        for tool in row["recent_tools"]:
            mark = "✓" if tool["status"] == "completed" else "·" if tool["status"] == "cancelled" else "✖"
            append_text(f"{mark} {tool['summary']} · {tool['status']} · {tool['duration_ms']}ms")
            if tool["input_preview"]:
                append_text(tool["input_preview"])
            if tool["output"]:
                append_text(display_text(tool["output"], 180))
    summary = (row["report"] or {}).get("summary")
    if summary:
        body.append(f"{BOLD}最新报告{RESET}")
        append_text(summary)
    if row["result_summary"] and row["result_summary"] != summary:
        body.append(f"{BOLD}结果摘要{RESET}")
        append_text(row["result_summary"])
    if row["end_reason"]:
        append_text(f"结束原因：{row['end_reason']}")

    actions: dict = {0: ("back", None)}
    visible = max(1, height - len(lines) - 2)
    # Keep at least one content row on short terminals.
    if height == 6:
        lines.pop()
    last = max(0, len(body) - visible)
    start = min(max(0, scroll), last)
    lines.extend(body[start : start + visible])
    lines += [""] * (height - 2 - len(lines))
    lines.append(f"{ACCENT}↑ 上滚{RESET}" if start else f"{SUBTLE}滚轮浏览 · 点击 ‹ 返回{RESET}")
    lines.append(
        (f"{ACCENT}↓ 下滚{RESET} · " if start < last else "")
        + f"{start + 1}–{min(start + visible, len(body))}/{len(body)}"
    )
    if start:
        actions[height - 2] = ("scroll", max(0, start - 3) - scroll)
    if start < last:
        actions[height - 1] = ("scroll", min(start + 3, last) - scroll)
    return [truncate_plain(line, width) for line in lines], actions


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
        active = [row for row in records if is_agent_active(row)]
        parts = [
            f"{TEXT}{display_text(row['name'])}{RESET} {SUBTLE}{stage_label(row)}{RESET}"
            for row in (active or records)[:2]
        ]
        lines.append(
            f"{BRAND_LIME}◆{RESET} {BOLD}子 Agent{RESET} {TEXT_FAINT}·{RESET} " + f" {TEXT_FAINT}/{RESET} ".join(parts)
        )
        if persistence_error:
            lines.append(f"{YELLOW}状态保存失败：{display_text(persistence_error)}{RESET}")
        elif records and (active or not todo_items):
            row = (active or records)[0]
            questions = [q for q in row["questions"] if q["actionable"]]
            detail = (
                f"{YELLOW}待回复：{display_text(questions[0]['question'])}{RESET}"
                if questions
                else f"{SUBTLE}{display_text(row['activities'][-1]['summary'])}{RESET}"
                if row["activities"]
                else f"{SUBTLE}{report_summary(row) or assignment_summary(row['task'])}{RESET}"
            )
            lines.append(detail)

    return [truncate_plain("  " + line, width) for line in lines]
