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
            available = height - 1 - len(lines) - bool(shown)
            if available < (3 if shown else 1):
                break
            if shown:
                lines.append(render_divider(width))
            color, icon = _agent_status_badge(row)
            tokens = row["input_tokens"] + row["output_tokens"]
            token_summary = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
            block = [
                f"{color}{icon}{RESET} {BRIGHT_WHITE}{BOLD}{display_text(row['name'])}{RESET}"
                f" {TEXT_FAINT}· {row['trace_id'][:8]}{RESET}",
                f"  {color}{stage_label(row)}{RESET} {TEXT_FAINT}·{RESET} "
                f"{SUBTLE}{round(row['elapsed_seconds'])}秒 · {row['tool_call_count']} 工具 · {token_summary} tok{RESET}"
                + (f" {TEXT_FAINT}· 历史{RESET}" if row["historical"] else ""),
            ]
            task_lines = [
                f"  {TEXT}{line}{RESET}"
                for line in wrap_text(assignment_summary(row["task"]), max(1, width - 2)).splitlines()[:2]
            ]
            dynamic = []
            questions = [q for q in row["questions"] if q["actionable"]]
            if questions:
                dynamic.append(f"  {YELLOW}待回复：{display_text(questions[0]['question'])}{RESET}")
            if row["end_reason"] and row["stage"] not in {"completed", "budget_exhausted"}:
                dynamic.append(f"  {YELLOW}原因：{display_text(row['end_reason'])}{RESET}")
            if row["activities"] and is_agent_active(row):
                dynamic.append(f"  {SUBTLE}当前：{display_text(row['activities'][-1]['summary'])}{RESET}")
            summary = report_summary(row)
            if summary:
                dynamic.append(f"  {TEXT}报告：{summary}{RESET}")
            proof = row["acceptance"]
            if proof["total"]:
                dynamic.append(f"  {SUBTLE}父任务验收 {proof['passed']}/{proof['total']}{RESET}")
            budget = min(5, available)
            if available > 3:
                budget = min(budget, available - 1)
            body_slots = max(0, budget - len(block))
            task_slots = min(2, max(0, body_slots - bool(dynamic)))
            block.extend(task_lines[:task_slots])
            block.extend(dynamic[: min(2, body_slots - min(task_slots, len(task_lines)))])
            for line in block[:available]:
                actions[len(lines)] = ("detail", row["trace_id"])
                lines.append(line)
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

    def append_text(text: str, *, indent: int = 2, style: str = TEXT) -> None:
        clean = "".join(char for char in text if char.isprintable() or char in "\n\t").expandtabs(4)
        body.extend(
            f"{' ' * indent}{style}{line}{RESET}" for line in wrap_text(clean, max(1, width - indent)).split("\n")
        )

    def append_section(title: str, *paragraphs: str, style: str = BOLD) -> None:
        if body:
            body.append("")
        body.append(f"{style}{title}{RESET}")
        for paragraph in paragraphs:
            append_text(paragraph)

    proof = row["acceptance"]
    if proof["total"]:
        append_section("父任务验收", f"{proof['passed']}/{proof['total']} 条通过")
    if row["activities"]:
        append_section("当前实时活动")
        for index, activity in enumerate(row["activities"]):
            if index:
                body.append("")
            tool = activity.get("tool")
            summary = f"{tool} · {activity['summary']}" if tool else activity["summary"]
            append_text(f"▸ {summary}")
            if activity.get("input_preview"):
                append_text(activity["input_preview"], indent=4, style=SUBTLE)
    questions = [question for question in row["questions"] if question["actionable"]]
    if questions:
        append_section("待回复问题", style=YELLOW)
        for question in questions:
            append_text(question["question"])
            append_text(f"/answer {question['id']} <内容>", style=SUBTLE)
    append_section("任务目标", row["task"])
    if row["recent_tools"]:
        append_section("最近工具调用")
        for index, tool in enumerate(row["recent_tools"]):
            if index:
                body.append("")
            mark = "✓" if tool["status"] == "completed" else "·" if tool["status"] == "cancelled" else "✖"
            append_text(f"{mark} {tool['summary']} · {tool['status']} · {tool['duration_ms']}ms")
            if tool["input_preview"]:
                append_text(tool["input_preview"], indent=4, style=SUBTLE)
            if tool["output"]:
                append_text(display_text(tool["output"], 180), indent=4, style=TEXT_FAINT)
    summary = (row["report"] or {}).get("summary")
    if summary:
        append_section("最新报告", summary)
    if row["result_summary"] and row["result_summary"] != summary:
        append_section("结果摘要", row["result_summary"])
    if row["end_reason"]:
        append_section("结束原因", row["end_reason"])

    actions: dict = {0: ("back", None)}
    # Keep at least one content row on short terminals.
    if height == 6:
        lines.pop()
    divided = height >= 12
    if divided:
        lines.append(render_divider(width))
    body_end = height - 2 - divided
    visible = body_end - len(lines)
    last = max(0, len(body) - visible)
    start = min(max(0, scroll), last)
    lines.extend(body[start : start + visible])
    lines += [""] * (body_end - len(lines))
    if divided:
        lines.append(render_divider(width))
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
