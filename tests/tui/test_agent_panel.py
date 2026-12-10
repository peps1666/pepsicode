from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pepsicode.agents.status import STEP_LIMIT_MESSAGE, format_trace_view, observe_activity, trace_view
from pepsicode.agents.trace import Activity, AgentReport, TraceManager
from pepsicode.core import session as sessions
from pepsicode.tui import app
from pepsicode.tui.agent_panel import render_agent_panel
from pepsicode.tui.chrome import SUBTLE, TEXT_FAINT, render_divider, string_display_width, strip_ansi
from pepsicode.tui.input_parser import MouseEvent, WheelEvent, parse_input_chunk
from pepsicode.tui.types import TranscriptEntry


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(sessions, "PEPSI_CODE_DIR", tmp_path)
    session = sessions.create_new_session(str(tmp_path))
    frames = []
    state = app.ScreenState(
        session=session,
        is_busy=True,
        input="keep my draft",
        transcript=[TranscriptEntry(id=1, kind="user", body="调查前端和后端")],
    )
    state.frame_renderer.draw = lambda lines, *_: frames.append(lines)
    args = SimpleNamespace(
        cwd=str(tmp_path),
        runtime={"model": "test-model"},
        permissions=SimpleNamespace(is_plan_mode=False, access_mode=SimpleNamespace(value="auto")),
    )
    return args, state, frames


def add_worker(manager, name="Explore"):
    node = manager.create(agent_type="explore", name=name, task="只读调查。\n调查主题：前端状态展示")
    manager.activity(node.trace_id, "read", Activity("read", "tool", "读取 src/client/provider.tsx"))
    return node


@pytest.fixture
def panel_view():
    manager = TraceManager()
    first = add_worker(manager, "First")
    second = add_worker(manager, "Second")
    view = trace_view(manager, {})
    by_id = {row["trace_id"]: row for row in view["records"]}
    view["records"] = [by_id[first.trace_id], by_id[second.trace_id]]
    return view


@pytest.mark.parametrize("height", [10, 11, 12, 24])
def test_list_only_inserts_card_dividers_when_a_full_header_and_content_fit(panel_view, height):
    width = 44
    lines, actions = render_agent_panel(panel_view, width, height)
    first, second = (row["trace_id"] for row in panel_view["records"])
    cards = {action[1] for action in actions.values() if action[0] == "detail"}
    assert cards == ({first} if height <= 11 else {first, second})
    if height <= 11:
        assert actions[height - 1] == ("page", 1)
        _, next_actions = render_agent_panel(panel_view, width, height, actions[height - 1][1])
        assert ("detail", second) in next_actions.values()
    for index in [index for index, line in enumerate(lines) if line == render_divider(width)][1:]:
        assert actions[index - 1] == ("detail", first)
        assert actions[index + 1] == ("detail", second)
    assert lines.count(render_divider(width)) == len(cards)  # Header divider plus the gaps between cards.
    assert lines[height - 2] == "" or actions[height - 2][0] == "detail"


def test_detail_separates_sections_and_indents_tool_context(panel_view):
    row = panel_view["records"][0]
    row.update(
        acceptance={"passed": 1, "total": 2},
        activities=[
            {"tool": "read_file", "summary": "Read docs", "input_preview": "README.md"},
            {"summary": "Review changes"},
        ],
        questions=[{"actionable": True, "question": "Proceed?", "id": "q1"}],
        recent_tools=[
            {
                "status": "completed",
                "summary": "Read config",
                "duration_ms": 5,
                "input_preview": "config",
                "output": "OK",
            },
            {"status": "cancelled", "summary": "Search logs", "duration_ms": 2, "input_preview": "", "output": ""},
        ],
        report={"summary": "Checked docs"},
        result_summary="Reviewed config",
        end_reason="Finished",
    )
    width, height = 44, 48
    lines, actions = render_agent_panel(
        panel_view, width, height, selected_trace_id=row["trace_id"], detail_view=panel_view
    )
    assert lines[4] == lines[-3] == render_divider(width)
    assert actions == {0: ("back", None)}
    plain = list(map(strip_ansi, lines))
    sections = (
        "父任务验收",
        "当前实时活动",
        "待回复问题",
        "任务目标",
        "最近工具调用",
        "最新报告",
        "结果摘要",
        "结束原因",
    )
    assert plain[5] == sections[0]
    for heading in sections:
        index = plain.index(heading)
        assert plain[index + 1].startswith("  ")
        if index > 5:
            assert lines[index - 1] == ""
    assert lines[plain.index("    README.md")].startswith(f"    {SUBTLE}")
    assert lines[plain.index("    OK")].startswith(f"    {TEXT_FAINT}")
    assert lines[plain.index("  ▸ Review changes") - 1] == ""
    assert lines[plain.index("  · Search logs · cancelled · 2ms") - 1] == ""


@pytest.mark.parametrize("width,height", [(1, 6), (8, 7), (14, 11), (18, 12), (36, 18), (44, 30)])
def test_panel_dimensions_and_detail_scroll_actions(panel_view, width, height):
    row = panel_view["records"][0]
    row["task"] = "\n".join(f"检查较长的任务内容 {number}" for number in range(40))
    for detail in (False, True):
        for scroll in (0, 3, 1000):
            lines, actions = render_agent_panel(
                panel_view,
                width,
                height,
                selected_trace_id=row["trace_id"] if detail else None,
                detail_view=panel_view,
                detail_scroll=scroll,
            )
            assert len(lines) == height
            assert all(string_display_width(line) <= width for line in lines)
            assert all(0 <= index < height for index in actions)
            if detail:
                assert actions[0] == ("back", None)
                if scroll < 1000:
                    assert actions[height - 1] == ("scroll", 3)
                if scroll:
                    assert actions[height - 2][0] == "scroll"
                    assert actions[height - 2][1] < 0


def test_trace_projection_does_not_wait_for_session_disk_lock(terminal):
    _, state, _ = terminal
    add_worker(state.session.agent_traces)
    cached = app._screen_trace_view(state)
    assert cached is not None

    with ThreadPoolExecutor(max_workers=1) as worker, state.session._tree_lock:
        deferred = worker.submit(app._screen_trace_view, state)
        assert deferred.result(timeout=2) is cached
        assert state.trace_refresh_deferred
    assert app._screen_trace_view(state) is cached
    assert not state.trace_refresh_deferred


@pytest.mark.parametrize("cols, rows", [(132, 30), (110, 20), (80, 24), (40, 12), (24, 8)])
def test_agents_appear_without_command_and_fit_resizes(terminal, monkeypatch, cols, rows):
    args, state, frames = terminal
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (cols, rows))
    app._render_stream_screen(args, state)
    assert "子 Agent" not in "\n".join(frames[-1])
    node = add_worker(state.session.agent_traces)
    app._render_stream_screen(args, state)
    frame = "\n".join(map(strip_ansi, frames[-1]))
    if rows >= 12:
        assert "子 Agent" in frame
    assert (state.agent_panel_start_col is not None) is (cols >= 110)
    assert len(frames[-1]) <= rows
    assert all(string_display_width(line) <= cols for line in frames[-1])
    assert state.input == "keep my draft"
    state.session.agent_traces.record_report(node.trace_id, AgentReport("r", "ready", "找到状态入口", None, False))
    state.session.agent_traces.complete(node.trace_id, "budget_exhausted", STEP_LIMIT_MESSAGE)
    app._render_stream_screen(args, state)
    if rows >= 20:
        assert "达到轮数上限" in strip_ansi("\n".join(frames[-1]))


def test_sidebar_click_and_session_switch(terminal, monkeypatch):
    args, state, frames = terminal
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (132, 30))
    node = add_worker(state.session.agent_traces)
    manager = state.session.agent_traces
    manager.record_tokens(node.trace_id, 1200, 34)
    recent = {"call_id": "finished", "tool": "read_file"}
    observe_activity(manager, node.trace_id, "tool/call", {**recent, "input": {"path": "README.md"}})
    observe_activity(
        manager,
        node.trace_id,
        "tool/result",
        {**recent, "status": "completed", "output": "Read the documentation", "duration_ms": 5},
    )
    manager.activity(
        node.trace_id, "read", Activity("read", "tool", "读取 src/client/provider.tsx", input_preview="provider.tsx")
    )
    before = list(state.transcript)
    app._render_stream_screen(args, state)
    clickable = [y for y, action in state.agent_panel_actions.items() if action == ("detail", node.trace_id)]
    assert len(clickable) >= 4
    y = clickable[2]
    x = state.agent_panel_start_col + 1
    # A sidebar click must not fold the conversation's activity on the same row.
    state.activity_header_rows[y] = 999
    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action, x, y), lambda: None)
    assert state.transcript == before
    assert state.agent_panel_selected_id == node.trace_id
    app._render_stream_screen(args, state)
    frame = strip_ansi("\n".join(frames[-1]))
    for label in ("‹ 返回列表", "当前实时活动", "1200 / 输出 34", "调查主题：前端状态展示", "Read the documentation"):
        assert label in frame
    assert all(string_display_width(line) <= 132 for line in frames[-1])
    assert not state.expanded_activity_groups
    assert state.input == "keep my draft"

    y = next(y for y, action in state.agent_panel_actions.items() if action == ("back", None))
    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action, x, y), lambda: None)
    app._render_stream_screen(args, state)
    assert state.agent_panel_selected_id is None
    assert ("detail", node.trace_id) in state.agent_panel_actions.values()

    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action, x, clickable[2]), lambda: None)
    assert state.agent_panel_selected_id == node.trace_id
    state.session = sessions.create_new_session(args.cwd)
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is None
    assert not state.agent_panel_actions
    assert state.agent_panel_selected_id is None
    assert state.agent_panel_detail_scroll == 0
    assert state.subagent_row_traces == {}


def test_side_panel_wheel_scrolls_details_without_moving_transcript(terminal, monkeypatch):
    args, state, frames = terminal
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (132, 20))
    manager = state.session.agent_traces
    node = manager.create(agent_type="general", name="Worker", task="\n".join(f"Task line {i}" for i in range(25)))
    state.transcript.extend(TranscriptEntry(i, "assistant", f"Message {i}") for i in range(2, 35))
    app._render_stream_screen(args, state)
    state.agent_panel_selected_id = node.trace_id
    app._render_stream_screen(args, state)
    state.transcript_scroll_offset = 4
    app._render_stream_screen(args, state)
    before = state.transcript_scroll_offset
    assert before == 4
    assert "Task line 0" in strip_ansi("\n".join(frames[-1]))
    [event] = parse_input_chunk(f"\x1b[<65;{state.agent_panel_start_col + 1};{state.transcript_top_row + 1}M").events
    assert isinstance(event, WheelEvent)
    assert (event.x, event.y) == (state.agent_panel_start_col, state.transcript_top_row)
    assert app._handle_normal_mode_wheel(args, state, event, lambda: app._render_stream_screen(args, state))
    assert state.agent_panel_detail_scroll == 3
    assert state.transcript_scroll_offset == before
    frame = strip_ansi("\n".join(frames[-1]))
    assert "Task line 0" not in frame
    assert "Task line 2" in frame


def test_status_and_sidebar_share_trace_projection(terminal, monkeypatch):
    args, state, frames = terminal
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (132, 30))
    project = Mock(wraps=app.session_trace_view)
    monkeypatch.setattr(app, "session_trace_view", project)
    node = add_worker(state.session.agent_traces)

    app._render_stream_screen(args, state)
    app._render_stream_screen(args, state)
    assert project.call_count == 1
    assert "provider.tsx" in "\n".join(frames[-1])

    state.session.agent_traces.activity(node.trace_id, "read", Activity("read", "tool", "Read README.md"))
    app._render_stream_screen(args, state)
    assert project.call_count == 2
    assert "README.md" in "\n".join(frames[-1])


def test_active_worker_stays_visible_ahead_of_many_finished_attempts(terminal, monkeypatch):
    args, state, frames = terminal
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (132, 30))
    node = add_worker(state.session.agent_traces, "Active")
    for _ in range(20):
        ended = add_worker(state.session.agent_traces, "Previous")
        state.session.agent_traces.complete(ended.trace_id)
    app._render_stream_screen(args, state)
    assert "Active" in "\n".join(frames[-1])
    assert ("detail", node.trace_id) in state.agent_panel_actions.values()
    y = next(y for y, action in state.agent_panel_actions.items() if action[0] == "page")
    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action, state.agent_panel_start_col, y), lambda: None)
    app._render_stream_screen(args, state)
    assert state.agent_panel_offset > 0
    assert "Previous" in "\n".join(frames[-1])
    add_worker(state.session.agent_traces, "NewWorker")
    app._render_stream_screen(args, state)
    assert state.agent_panel_offset == 0
    assert "NewWorker" in "\n".join(frames[-1])


def test_status_text_preserves_report_and_deduplicates_old_limit_errors():
    manager = TraceManager()
    node = add_worker(manager)
    manager.record_report(node.trace_id, AgentReport("r", "ready", "前端状态由轮询更新", None, False))
    manager.complete(node.trace_id, "failed", STEP_LIMIT_MESSAGE, result_summary=STEP_LIMIT_MESSAGE)
    output = format_trace_view(trace_view(manager, {}))
    assert "达到轮数上限" in output
    assert "前端状态由轮询更新" in output
    assert "调查主题：前端状态展示" in output
    assert "只读调查" not in output
    assert STEP_LIMIT_MESSAGE not in output
    assert "failed" not in output
    manager.set_persistence_error("disk unavailable")
    assert "保存失败" in format_trace_view(trace_view(manager, {}, offset=10))


def test_sidebar_renders_todos_and_toggles_manually_via_ctrl_b_and_panel_command(terminal, monkeypatch):
    from pepsicode.tui.input_parser import TerminalInputDecoder

    args, state, frames = terminal
    state.is_busy = False
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (132, 30))

    # Empty auto mode hides sidebar
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is None
    assert "Todo" not in strip_ansi("\n".join(frames[-1]))

    # Ctrl+B opens sidebar manually even before Todos or sub-agents exist
    for event in TerminalInputDecoder().feed(b"\x02"):
        app._handle_normal_mode_event(args, state, event, lambda: None)
    assert state.sidebar_mode == "open"
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is not None
    assert "侧边栏" in strip_ansi("\n".join(frames[-1]))

    # Adding Todos displays Todo section in sidebar and keeps sub-agent click actions working
    state.session.task_control["todos"] = [
        {"id": "t1", "content": "编写 TDD 失败测试", "status": "completed"},
        {"id": "t2", "content": "实现核心逻辑", "status": "in_progress"},
        {"id": "t3", "content": "运行全量回归", "status": "pending"},
    ]
    node = add_worker(state.session.agent_traces)
    app._render_stream_screen(args, state)
    panel_text = strip_ansi("\n".join(frames[-1]))
    assert "Todo" in panel_text and "1/3 完成" in panel_text
    assert "编写 TDD 失败测试" in panel_text and "实现核心逻辑" in panel_text
    assert "子 Agent" in panel_text
    assert ("detail", node.trace_id) in state.agent_panel_actions.values()

    # Ctrl+B collapses the active sidebar to reclaim full transcript width
    for event in TerminalInputDecoder().feed(b"\x02"):
        app._handle_normal_mode_event(args, state, event, lambda: None)
    assert state.sidebar_mode == "closed"
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is None
    assert "编写 TDD 失败测试" not in strip_ansi("\n".join(frames[-1]))

    # /panel auto restores automatic visibility (works even while busy)
    state.is_busy = True
    app._handle_input(args, state, lambda: None, "/panel auto")
    assert state.sidebar_mode == "auto"
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is not None

    # Narrow terminal (<110 cols) shows compact Todo strip unless closed
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (80, 24))
    app._render_stream_screen(args, state)
    narrow_text = strip_ansi("\n".join(frames[-1]))
    assert "Todo · 1/3 · 实现核心逻辑" in narrow_text
    app._handle_input(args, state, lambda: None, "/panel off")
    app._render_stream_screen(args, state)
    assert "Todo · 1/3" not in strip_ansi("\n".join(frames[-1]))
