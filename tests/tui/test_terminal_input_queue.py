import threading

import pytest

from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.tui import app
from pepsicode.tui.chrome import strip_ansi
from pepsicode.tui.input_parser import KeyEvent, MouseEvent, TerminalInputDecoder
from pepsicode.types import StreamToken


@pytest.mark.parametrize("cancel", [False, True])
def test_terminal_runs_queued_input_and_returns_unsent_drafts(tmp_path, monkeypatch, cancel):
    started, release = threading.Event(), threading.Event()
    requests = []
    monkeypatch.setattr(app, "save_history_entries", lambda entries: None)

    class Model(MockModelAdapter):
        def next_stream(self, messages):
            requests.append([dict(message) for message in messages])
            if len(requests) == 1:
                started.set()
                assert release.wait(3)
            yield StreamToken(type="text", content="done")
            yield StreamToken(type="done")

    args = app.TtyAppArgs(
        runtime={"verificationMode": "off"},
        model=Model(),
        tools=ToolRegistry([]),
        messages=[{"role": "system", "content": "test"}],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path), mode="full_access"),
    )
    state = app.ScreenState()
    try:
        app._handle_input(args, state, lambda: None, "initial task")
        assert started.wait(2)
        state.input, state.cursor_offset = "adjust current task", 19
        app._handle_normal_mode_key(args, state, KeyEvent(name="return", ctrl=False, meta=False), [], lambda: None)
        state.input, state.cursor_offset = "next task", 9
        for event in TerminalInputDecoder().feed(b"\x1b\r"):
            app._handle_event(args, state, event, lambda: None, threading.Event(), {})
        assert state.input == "" and len(state.pending_inputs) == 2
        assert [item["mode"] for item in state.pending_inputs] == ["steer", "follow_up"]
        state.input, state.cursor_offset = "still editing", 13
        if cancel:
            state.cancellation_event.set()
        release.set()
        state.agent_thread.join(3)
        assert not state.agent_thread.is_alive()
        app._collect_agent_result(args, state)
        assert state.pending_inputs == []
        if cancel:
            assert state.input == "adjust current task\n\nnext task\n\nstill editing"
            assert len(requests) == 1
        else:
            assert state.input == "still editing"
            assert len(requests) == 3
            assert [entry.body for entry in state.transcript if entry.kind == "user"] == [
                "initial task",
                "adjust current task",
                "next task",
            ]
    finally:
        release.set()
        state.cancellation_event.set()
        if state.agent_thread:
            state.agent_thread.join(3)


def test_terminal_queue_prefix_and_take_back_keep_the_existing_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "save_history_entries", lambda entries: None)
    args = app.TtyAppArgs(
        runtime=None,
        model=MockModelAdapter(),
        tools=ToolRegistry([]),
        messages=[],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path)),
    )
    state = app.ScreenState(is_busy=True, input="/queue next task")

    def update(data):
        state.pending_inputs = data["pending"]
        state.returned_inputs.extend(item["content"] for item in data["returned"])

    state.input_queue.start(update)
    app._handle_normal_mode_return(args, state, [], lambda: None)
    assert state.input == "" and state.pending_inputs[0]["mode"] == "follow_up"
    state.input = "draft"
    app._handle_normal_mode_key(args, state, KeyEvent(name="up", ctrl=False, meta=True), [], lambda: None)
    assert state.input == "next task\n\ndraft"
    assert not state.pending_inputs


def test_busy_slash_command_is_not_executed_or_discarded(tmp_path):
    args = app.TtyAppArgs(
        runtime=None,
        model=MockModelAdapter(),
        tools=ToolRegistry([]),
        messages=[],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path)),
    )
    state = app.ScreenState(is_busy=True, input="/permissions full_access")
    state.input_queue.start()
    app._handle_normal_mode_return(args, state, [], lambda: None)
    assert state.input == "/permissions full_access"
    assert "slash commands" in state.status
    assert args.permissions.access_mode.value != "full_access"


@pytest.mark.parametrize("payload", [b"\x1b\r", b"\x1b\n", b"\x1b\r\n"])
def test_alt_enter_bytes_decode_as_one_modified_return(payload):
    assert TerminalInputDecoder().feed(payload) == [KeyEvent(name="return", ctrl=False, meta=True)]


@pytest.mark.parametrize("payload", [b"\x1b\r", b"\x1b\n"])
def test_alt_enter_split_across_reads_still_decodes_as_modified_return(payload):
    decoder = TerminalInputDecoder()
    events = []
    for byte in payload:
        events.extend(decoder.feed(bytes([byte])))
    assert events == [KeyEvent(name="return", ctrl=False, meta=True)]


def test_ctrl_x_decodes_as_key_event():
    assert TerminalInputDecoder().feed(b"\x18") == [KeyEvent(name="x", ctrl=True, meta=False)]


def test_busy_candidate_queue_renders_items_and_action_buttons(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (100, 26))
    args = app.TtyAppArgs(
        runtime={"model": "mock-model", "reasoningEffort": "default"},
        model=MockModelAdapter(),
        tools=ToolRegistry([]),
        messages=[{"role": "user", "content": "hi"}],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path)),
    )
    state = app.ScreenState(is_busy=True, input="马上改这个", cursor_offset=5)
    app._push_transcript_entry(state, kind="user", body="正在回答的任务")
    state.pending_inputs = [
        {"id": "q1", "mode": "steer", "content": "先检查边界"},
        {"id": "q2", "mode": "follow_up", "content": "再跑测试"},
    ]
    app._render_stream_screen(args, state)
    frame = strip_ansi(capsys.readouterr().out)
    assert "待发送候选 (2)" in frame
    assert "先检查边界" in frame and "再跑测试" in frame
    assert "[停止并立即发送]" in frame and "[取回]" in frame
    assert "[加入候选 Enter]" in frame and "[停止并立即发送 Ctrl+X]" in frame and "[停止 Ctrl+C]" in frame
    kinds = {act[0] for _, _, _, act in state.composer_actions}
    assert {"enqueue_steer", "stop_and_send", "stop_turn", "stop_and_send_queued", "remove_queued"} <= kinds


def test_ctrl_x_stops_current_turn_and_sends_draft_immediately(tmp_path, monkeypatch):
    started, release, second_done = threading.Event(), threading.Event(), threading.Event()
    requests = []
    monkeypatch.setattr(app, "save_history_entries", lambda entries: None)

    class Model(MockModelAdapter):
        def next_stream(self, messages):
            requests.append([dict(m) for m in messages])
            if len(requests) == 1:
                started.set()
                assert release.wait(3)
                yield StreamToken(type="text", content="first")
            else:
                yield StreamToken(type="text", content="second")
                second_done.set()
            yield StreamToken(type="done")

    args = app.TtyAppArgs(
        runtime={"verificationMode": "off"},
        model=Model(),
        tools=ToolRegistry([]),
        messages=[{"role": "system", "content": "test"}],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path), mode="full_access"),
    )
    state = app.ScreenState()
    try:
        app._handle_input(args, state, lambda: None, "first task")
        assert started.wait(2)
        state.input, state.cursor_offset = "urgent interrupt task", 21
        for ev in TerminalInputDecoder().feed(b"\x18"):
            app._handle_event(args, state, ev, lambda: None, threading.Event(), {})
        assert state.cancellation_event.is_set()
        assert state.pending_interrupt_send == "urgent interrupt task"
        assert state.input == ""
        release.set()
        state.agent_thread.join(3)
        assert app._collect_agent_result(args, state)
        assert app._dispatch_post_turn_followup(args, state, lambda: None)
        assert second_done.wait(3)
        state.agent_thread.join(3)
        app._collect_agent_result(args, state)
        assert state.pending_interrupt_send is None
        assert len(requests) == 2
        assert any(m.get("role") == "user" and m.get("content") == "urgent interrupt task" for m in requests[1])
        assert [e.body for e in state.transcript if e.kind == "user"] == ["first task", "urgent interrupt task"]
    finally:
        release.set()
        state.cancellation_event.set()
        if state.agent_thread:
            state.agent_thread.join(3)


def test_clicking_stop_and_send_on_candidate_dispatches_without_duplicating_draft(tmp_path, monkeypatch):
    started, release, second_done = threading.Event(), threading.Event(), threading.Event()
    requests = []
    monkeypatch.setattr(app, "save_history_entries", lambda entries: None)
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (100, 26))

    class Model(MockModelAdapter):
        def next_stream(self, messages):
            requests.append([dict(m) for m in messages])
            if len(requests) == 1:
                started.set()
                assert release.wait(3)
            else:
                second_done.set()
            yield StreamToken(type="text", content="ok")
            yield StreamToken(type="done")

    args = app.TtyAppArgs(
        runtime={"verificationMode": "off", "model": "mock-model"},
        model=Model(),
        tools=ToolRegistry([]),
        messages=[{"role": "system", "content": "test"}],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path), mode="full_access"),
    )
    state = app.ScreenState()
    try:
        app._handle_input(args, state, lambda: None, "initial task")
        assert started.wait(2)
        state.input, state.cursor_offset = "keep in draft", 13
        app._handle_normal_mode_return(args, state, [], lambda: None, input_mode="steer")
        state.input, state.cursor_offset = "send me right now", 17
        app._handle_normal_mode_return(args, state, [], lambda: None, input_mode="follow_up")
        assert len(state.pending_inputs) == 2
        second_id = state.pending_inputs[1]["id"]
        app._render_stream_screen(args, state)
        hit = next((r, x0) for r, x0, _, act in state.composer_actions if act == ("stop_and_send_queued", second_id))
        for action in ("press", "release"):
            app._handle_event(
                args, state, MouseEvent(action=action, x=hit[1] + 1, y=hit[0]), lambda: None, threading.Event(), {}
            )
        assert state.cancellation_event.is_set()
        assert state.pending_interrupt_send == "send me right now"
        release.set()
        state.agent_thread.join(3)
        assert app._collect_agent_result(args, state)
        assert state.input == "keep in draft"
        assert app._dispatch_post_turn_followup(args, state, lambda: None)
        assert second_done.wait(3)
        state.agent_thread.join(3)
        app._collect_agent_result(args, state)
        assert any(m.get("role") == "user" and m.get("content") == "send me right now" for m in requests[1])
        assert state.input == "keep in draft"
    finally:
        release.set()
        state.cancellation_event.set()
        if state.agent_thread:
            state.agent_thread.join(3)


def test_cancel_pending_interrupt_send_and_alt_s_trigger(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "save_history_entries", lambda entries: None)
    args = app.TtyAppArgs(
        runtime=None,
        model=MockModelAdapter(),
        tools=ToolRegistry([]),
        messages=[],
        cwd=str(tmp_path),
        permissions=PermissionManager(str(tmp_path)),
    )
    state = app.ScreenState(is_busy=True, input="quick interrupt", cursor_offset=15)
    for ev in TerminalInputDecoder().feed(b"\x1bs"):
        app._handle_event(args, state, ev, lambda: None, threading.Event(), {})
    assert state.cancellation_event.is_set()
    assert state.pending_interrupt_send == "quick interrupt"
    assert state.input == ""
    app._handle_normal_mode_key(args, state, KeyEvent(name="escape", ctrl=False, meta=False), [], lambda: None)
    assert state.pending_interrupt_send is None
    assert state.input == "quick interrupt"
