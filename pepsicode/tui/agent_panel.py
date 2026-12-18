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

_TODO_BADGES = {"completed": (BRAND_LIME, "✓", SUBTLE), "in_progress": (YELLOW, "▸", BRIGHT_WHITE)}


def panel_width(cols: int, height: int) -> int:
    return min(44, cols // 3) if cols >= 110 and height >= 10 else 0


def _agent_status_badge(row: dict) -> tuple[str, str]:
    stage = row["stage"]
    if stage == "failed":
        return BRIGHT_RED, "✖"
    if stage in {"budget_exhausted", "waiting_user", "waiting_approval"}:
        return YELLOW, "●"
    if row["ended_at"] is None and not row["historical"] and stage not in {"queued", "recovery_pending"}:
        return BRAND_LIME, "●"
    return (GREEN, "✓") if stage == "completed" else (SUBTLE, "·")


def _render_todo_section(todos: list[dict], width: int, max_rows: int) -> list[str]:
    if not todos or max_rows < 2:
        return []
    done = sum(item.get("status") == "completed" for item in todos)
    in_progress = sum(item.get("status") == "in_progress" for item in todos)
    summary = f"{BRAND_LIME}{done}/{len(todos)} 完成{RESET}" + (
        f" {TEXT_FAINT}·{RESET} {YELLOW}{in_progress} 进行中{RESET}" if in_progress else ""
    )
    lines = [f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}Todo{RESET}  {summary}"]
    avail = max(1, max_rows - 1)
    hidden = max(0, len(todos) - avail)
    shown_limit = avail - 1 if hidden > 0 and avail >= 2 else avail
    for item in todos[:shown_limit]:
        color, icon, text_style = _TODO_BADGES.get(str(item.get("status", "pending")), (SUBTLE, "○", TEXT))
        content = display_text(str(item.get("content", "")).strip() or "（未命名任务）")
        lines.append(truncate_plain(f"{color}{icon}{RESET} {text_style}{content}{RESET}", width))
    if hidden > 0 and len(lines) < max_rows:
        lines.append(f"{TEXT_FAINT}… 另有 {len(todos) - shown_limit} 项（/tasks 查看）{RESET}")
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
        if (
            row := next((it for it in detail_view["records"] if it["trace_id"] == selected_trace_id), None)
        ) is not None:
            return _render_agent_detail(row, width, height, detail_scroll)
    persistence_error = view["persistence_error"] if view else None
    todo_items = list(todos or [])
    has_agents = bool(records or persistence_error)
    actions: dict = {}
    lines: list[str] = []
    shown = 0
    if not todo_items and not has_agents:
        lines = [
            f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}侧边栏{RESET}",
            f"{TEXT_FAINT}Todo 与子 Agent 状态{RESET}",
            *([render_divider(width)] if height >= 10 else []),
            f"{SUBTLE}暂无 Todo 或子 Agent{RESET}",
        ]
        footer = f"{TEXT_FAINT}Ctrl+B 收起面板 · /panel auto{RESET}"
    else:
        if todo_items:
            budget = min(len(todo_items) + 1, max(3, height // 2 - 1)) if has_agents else max(2, height - 2)
            lines.extend(_render_todo_section(todo_items, width, budget))
            if has_agents and len(lines) < height - 4:
                lines.append(render_divider(width))
        if has_agents:
            offset = min(max(0, offset), max(0, len(records) - 1))
            active = sum(map(is_agent_active, records))
            active_txt = f"{BRAND_LIME}● {active} 个执行中{RESET}" if active else f"{SUBTLE}0 个执行中{RESET}"
            lines.append(f"{BRAND_LIME}◆{RESET} {BRIGHT_WHITE}{BOLD}子 Agent{RESET}  {active_txt}")
            if not todo_items:
                lines.append(f"{TEXT_FAINT}自动更新 · 点击卡片查看详情{RESET}")
            if height >= 10 and len(lines) < height - 2:
                lines.append(render_divider(width))
            if persistence_error and len(lines) < height - 1:
                lines.append(f"{YELLOW}保存失败：{display_text(persistence_error)}{RESET}")
            for row in records[offset:]:
                avail = height - 1 - len(lines) - bool(shown)
                if avail < (3 if shown else 1):
                    break
                if shown:
                    lines.append(render_divider(width))
                color, icon = _agent_status_badge(row)
                tokens = row["input_tokens"] + row["output_tokens"]
                tok_str = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
                block = [
                    f"{color}{icon}{RESET} {BRIGHT_WHITE}{BOLD}{display_text(row['name'])}{RESET} {TEXT_FAINT}· {row['trace_id'][:8]}{RESET}",
                    f"  {color}{stage_label(row)}{RESET} {TEXT_FAINT}·{RESET} "
                    f"{SUBTLE}{round(row['elapsed_seconds'])}秒 · {row['tool_call_count']} 工具 · {tok_str} tok{RESET}"
                    + (f" {TEXT_FAINT}· 历史{RESET}" if row["historical"] else ""),
                ]
                task_lines = [
                    f"  {TEXT}{ln}{RESET}"
                    for ln in wrap_text(assignment_summary(row["task"]), max(1, width - 2)).splitlines()[:2]
                ]
                dynamic = []
                if qs := [q for q in row["questions"] if q["actionable"]]:
                    dynamic.append(f"  {YELLOW}待回复：{display_text(qs[0]['question'])}{RESET}")
                if row["end_reason"] and row["stage"] not in {"completed", "budget_exhausted"}:
                    dynamic.append(f"  {YELLOW}原因：{display_text(row['end_reason'])}{RESET}")
                if row["activities"] and is_agent_active(row):
                    dynamic.append(f"  {SUBTLE}当前：{display_text(row['activities'][-1]['summary'])}{RESET}")
                if summary := report_summary(row):
                    dynamic.append(f"  {TEXT}报告：{summary}{RESET}")
                if row["acceptance"]["total"]:
                    dynamic.append(
                        f"  {SUBTLE}父任务验收 {row['acceptance']['passed']}/{row['acceptance']['total']}{RESET}"
                    )
                budget = min(5, avail, avail - 1) if avail > 3 else min(5, avail)
                body_slots = max(0, budget - len(block))
                task_slots = min(2, max(0, body_slots - bool(dynamic)))
                block.extend(task_lines[:task_slots])
                block.extend(dynamic[: min(2, body_slots - min(task_slots, len(task_lines)))])
                for ln in block[:avail]:
                    actions[len(lines)] = ("detail", row["trace_id"])
                    lines.append(ln)
                shown += 1
        if shown and offset + shown < len(records):
            footer = f"{ACCENT}下一页 ›{RESET}  {SUBTLE}· {offset + 1}–{offset + shown}/{len(records)}{RESET}"
            actions[height - 1] = ("page", offset + shown)
        elif has_agents and offset:
            footer = f"{ACCENT}回到最新执行 ↑{RESET}"
            actions[height - 1] = ("page", 0)
        else:
            footer = f"{TEXT_FAINT}点击卡片查看详情 · Ctrl+B 收起{RESET}"
    lines = lines[: max(0, height - 1)]
    lines.extend([""] * max(0, height - 1 - len(lines)) + [footer])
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
        clean = "".join(ch for ch in text if ch.isprintable() or ch in "\n\t").expandtabs(4)
        body.extend(f"{' ' * indent}{style}{ln}{RESET}" for ln in wrap_text(clean, max(1, width - indent)).split("\n"))

    def append_section(title: str, *paragraphs: str, style: str = BOLD) -> None:
        if body:
            body.append("")
        body.append(f"{style}{title}{RESET}")
        for p in paragraphs:
            append_text(p)

    if row["acceptance"]["total"]:
        append_section("父任务验收", f"{row['acceptance']['passed']}/{row['acceptance']['total']} 条通过")
    if row["activities"]:
        append_section("当前实时活动")
        for idx, act in enumerate(row["activities"]):
            if idx:
                body.append("")
            prefix = f"{act['tool']} · " if act.get("tool") else ""
            append_text(f"▸ {prefix}{act['summary']}")
            if act.get("input_preview"):
                append_text(act["input_preview"], indent=4, style=SUBTLE)
    if qs := [q for q in row["questions"] if q["actionable"]]:
        append_section("待回复问题", style=YELLOW)
        for q in qs:
            append_text(q["question"])
            append_text(f"/answer {q['id']} <内容>", style=SUBTLE)
    append_section("任务目标", row["task"])
    if row["recent_tools"]:
        append_section("最近工具调用")
        for idx, tool in enumerate(row["recent_tools"]):
            if idx:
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
    if height == 6:
        lines.pop()
    divided = height >= 12
    if divided:
        lines.append(render_divider(width))
    body_end = height - 2 - divided
    visible = body_end - len(lines)
    last = max(0, len(body) - visible)
    start = min(max(0, scroll), last)
    lines.extend(
        body[start : start + visible] + [""] * (body_end - len(lines) - min(visible, max(0, len(body) - start)))
    )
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


def render_agent_strip(view: dict | None, width: int, *, todos: list[dict] | None = None) -> list[str]:
    records = view["records"] if view else []
    persistence_error = view["persistence_error"] if view else None
    todo_items = list(todos or [])
    lines: list[str] = []
    if todo_items:
        done = sum(it.get("status") == "completed" for it in todo_items)
        cur = next(
            (it for it in todo_items if it.get("status") == "in_progress"),
            next((it for it in todo_items if it.get("status") != "completed"), todo_items[-1]),
        )
        cur_txt = display_text(str(cur.get("content", "")).strip())
        lines.append(
            f"{BRAND_LIME}◆{RESET} {BOLD}Todo{RESET} {TEXT_FAINT}·{RESET} {BRAND_LIME}{done}/{len(todo_items)}{RESET}"
            + (f" {TEXT_FAINT}·{RESET} {SUBTLE}{cur_txt}{RESET}" if cur_txt else "")
        )
    if records or persistence_error:
        active = [r for r in records if is_agent_active(r)]
        parts = [
            f"{TEXT}{display_text(r['name'])}{RESET} {SUBTLE}{stage_label(r)}{RESET}" for r in (active or records)[:2]
        ]
        lines.append(
            f"{BRAND_LIME}◆{RESET} {BOLD}子 Agent{RESET} {TEXT_FAINT}·{RESET} " + f" {TEXT_FAINT}/{RESET} ".join(parts)
        )
        if persistence_error:
            lines.append(f"{YELLOW}状态保存失败：{display_text(persistence_error)}{RESET}")
        elif records and (active or not todo_items):
            row = (active or records)[0]
            qs = [q for q in row["questions"] if q["actionable"]]
            lines.append(
                f"{YELLOW}待回复：{display_text(qs[0]['question'])}{RESET}"
                if qs
                else f"{SUBTLE}{display_text(row['activities'][-1]['summary'])}{RESET}"
                if row["activities"]
                else f"{SUBTLE}{report_summary(row) or assignment_summary(row['task'])}{RESET}"
            )
    return [truncate_plain("  " + line, width) for line in lines]
