from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pepsicode.agents.status import STEP_LIMIT_MESSAGE, format_trace_view, trace_view
from pepsicode.agents.trace import Activity, AgentReport, TraceManager
from pepsicode.core import session as sessions
from pepsicode.tui import app
from pepsicode.tui.chrome import string_display_width, strip_ansi
from pepsicode.tui.input_parser import MouseEvent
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
    app._render_stream_screen(args, state)
    y = next(y for y, action in state.agent_panel_actions.items() if action == ("detail", node.trace_id))
    x = state.agent_panel_start_col + 1
    # A sidebar click must not fold the conversation's activity on the same row.
    state.activity_header_rows[y] = 999
    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action, x, y), lambda: None)
    assert node.trace_id in state.transcript[-1].body
    assert "调查主题：前端状态展示" in state.transcript[-1].body
    assert not state.expanded_activity_groups
    assert state.input == "keep my draft"
    state.session = sessions.create_new_session(args.cwd)
    app._render_stream_screen(args, state)
    assert state.agent_panel_start_col is None
    assert not state.agent_panel_actions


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
