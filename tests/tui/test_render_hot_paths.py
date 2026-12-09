import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pepsicode.core.session import AutosaveManager, create_new_session
from pepsicode.tui import app, markdown, transcript
from pepsicode.tui.chrome import string_display_width, truncate_plain, wrap_text
from pepsicode.tui.screen import highlight_columns
from pepsicode.tui.types import TranscriptEntry


def test_stream_render_reuses_history_and_invalidates_changed_entries(monkeypatch):
    rendered = []
    original = app.render_markdownish

    def markdown(text, width=None):
        rendered.append(text)
        return original(text, width)

    monkeypatch.setattr(app, "render_markdownish", markdown)
    old = TranscriptEntry(701, "assistant", "Completed message for cache test")
    live = TranscriptEntry(702, "assistant", "Partial message for cache test")
    app._build_stream_transcript_lines([old, live], 64, streaming_entry_id=live.id)
    live.body += " continued"
    app._build_stream_transcript_lines([old, live], 64, streaming_entry_id=live.id)
    app._build_stream_transcript_lines([old, live], 64)
    assert rendered == [old.body, "Partial message for cache test", live.body, live.body]


def test_ansi_width_truncation_and_highlighting_keep_terminal_styles():
    text = "\x1b[31m中e\u0301文\x1b[0m tail \x1b[32mrest\x1b[0m"
    assert string_display_width(text) == 15
    assert truncate_plain(text, 6) == "\x1b[31m中e\u0301...\x1b[0m\x1b[32m\x1b[0m"
    assert highlight_columns("A中\x1b[0mB", 1, 3) == "A\x1b[7m中\x1b[0m\x1b[7m\x1b[27mB"
    assert wrap_text("\x1b[31m中文中文\x1b[0m", 4) == "\x1b[31m中文\x1b[0m\n\x1b[31m中文\x1b[0m"


def test_scrollbar_reuses_layout_until_content_fits(monkeypatch):
    args = SimpleNamespace(runtime=None, cwd=".", messages=[])
    state = app.ScreenState(frame_renderer=Mock())
    state.transcript = [TranscriptEntry(1, "assistant", "```text\n" + "A line\n" * 50)]
    state.streaming_entry_id = 1
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (80, 24))
    original = app._layout_stream_transcript
    render = Mock(wraps=original)
    monkeypatch.setattr(app, "_layout_stream_transcript", render)

    app._render_stream_screen(args, state)
    assert state.scrollbar_rect is not None
    assert [call.args[1] for call in render.call_args_list] == [78]
    render.reset_mock()
    app._render_stream_screen(args, state)
    assert [call.args[1] for call in render.call_args_list] == [78]

    state.transcript[0].body = "Short"
    app._render_stream_screen(args, state)
    assert state.scrollbar_rect is None
    assert render.call_args.args[1] == 80


def test_streaming_code_only_highlights_the_changed_tail(monkeypatch):
    markdown._code_line_layout.cache_clear()
    highlight = Mock(wraps=markdown._highlight_code_line)
    monkeypatch.setattr(markdown, "_highlight_code_line", highlight)
    body = "```python\n" + "".join(f"completed_{i:03d} = {i}  # stream cache\n" for i in range(400)) + "x"
    entry = TranscriptEntry(1, "assistant", body)
    first = app._build_stream_transcript_lines([entry], 80, streaming_entry_id=1)
    assert highlight.call_count == 401

    highlight.reset_mock()
    entry.body += " = 2"
    second = app._build_stream_transcript_lines([entry], 80, streaming_entry_id=1)
    assert highlight.call_args_list == [(("x = 2", "python"), {})]
    assert first[:-2] == second[:-2]
    assert first[-2] != second[-2]


def test_legacy_line_count_cache_is_bounded(monkeypatch):
    cache = {}
    monkeypatch.setattr(transcript, "_line_count_cache", cache)
    monkeypatch.setattr(transcript, "_LINE_COUNT_CACHE_MAX_SIZE", 4)
    entries = [TranscriptEntry(i, "assistant", f"Cache test {i}") for i in range(20)]
    total = transcript._compute_total_lines(entries)
    assert len(cache) <= 4
    entries[-1].body += "\nOne more line"
    assert transcript._compute_total_lines(entries) == total + 1
    assert len(cache) <= 4


def test_autosave_only_snapshots_periodic_changes(monkeypatch):
    session = object()
    state = app.ScreenState(autosave=AutosaveManager(session, interval=10))
    clock = Mock(return_value=100)
    monkeypatch.setattr("pepsicode.core.session.time.time", clock)
    state.autosave._last_save_time = 100
    snapshot = Mock()
    save = Mock()
    monkeypatch.setattr(app, "_snapshot_session", snapshot)
    monkeypatch.setattr("pepsicode.core.session.save_session", save)

    app._autosave_if_due(None, state)
    app._push_transcript_entry(state, kind="assistant", body="Changed")
    app._autosave_if_due(None, state)
    snapshot.assert_not_called()

    clock.return_value = 110
    app._autosave_if_due(None, state)
    clock.return_value = 120
    app._autosave_if_due(None, state)
    snapshot.assert_called_once_with(None, state)
    save.assert_called_once_with(session)


def test_autosave_and_history_use_one_io_thread(monkeypatch, tmp_path):
    started, release = threading.Event(), threading.Event()
    session = create_new_session(str(tmp_path))
    state = app.ScreenState(session=session, autosave=AutosaveManager(session, interval=0))
    snapshot = Mock()
    writes = []

    def save_session(data):
        writes.append((data, threading.get_ident()))
        started.set()
        assert release.wait(2)

    def save_history(entries):
        writes.append((entries, threading.get_ident()))

    monkeypatch.setattr(app, "_snapshot_session", snapshot)
    monkeypatch.setattr(app, "save_session", save_session)
    monkeypatch.setattr(app, "save_history_entries", save_history)
    with ThreadPoolExecutor(max_workers=1) as worker:
        state.io_worker = worker
        state.session_changed.set()
        app._autosave_if_due(None, state)
        try:
            assert started.wait(2)
            assert state.autosave_pending is not None and not state.autosave_pending.done()
            history = app._queue_ui_write(state, app.save_history_entries, ["test"])
            assert history is not None and not history.done()
            app._autosave_if_due(None, state)
            snapshot.assert_called_once_with(None, state)
        finally:
            release.set()
        history.result(timeout=2)
    assert [data for data, _ in writes] == [session, ["test"]]
    assert writes[0][1] == writes[1][1] != threading.get_ident()


def test_durable_input_error_restores_a_draft_without_clobbering_new_text(tmp_path):
    args = SimpleNamespace(cwd=str(tmp_path))
    state = app.ScreenState(input="old draft", cursor_offset=9)
    with ThreadPoolExecutor(max_workers=1) as worker:
        state.io_worker = worker
        app._enqueue_tty_input(args, state, state.input, "steer")
        assert state.input == ""
        state.input, state.cursor_offset = "new draft", 9
        worker.submit(lambda: None).result(timeout=2)
        assert app._drain_input_writes(state)
    assert state.input == "old draft\n\nnew draft"
    assert state.cursor_offset == len(state.input)
    assert state.status == "The task is finishing; send this input as a new task"
    assert not state.history


def test_pending_approval_key_can_fall_through_to_other_handlers():
    state = app.ScreenState(pending_approval=app.PendingApproval({"choices": [{"key": "1"}]}, Mock()))
    approved = threading.Event()
    assert not app._handle_pending_approval_key(state, app.KeyEvent("left", False, False), Mock(), approved, {})
    assert not approved.is_set()


def test_throttle_wakes_only_on_transition_and_exposes_render_deadline(monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(app, "_ui_clock", clock)
    draw, wake = Mock(), Mock()
    renderer = app._ThrottledRenderer(draw, wake=wake)
    renderer.force()
    renderer.request()
    renderer.request()
    renderer.flush()
    wake.assert_called_once()
    draw.assert_called_once()
    assert renderer.deadline() == 100.016
    clock.return_value = 100.016
    renderer.flush()
    assert draw.call_count == 2
    assert renderer.deadline() is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX select supports pipes")
def test_posix_wake_pipe_delivers_worker_and_stdin_readiness(monkeypatch):
    fd, writer = os.pipe()
    with os.fdopen(fd, "rb") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        wakeup = app._TerminalWakeup()
        try:
            worker = threading.Thread(target=wakeup.notify)
            worker.start()
            assert not wakeup.wait(2, active=False)
            worker.join(timeout=2)
            assert not worker.is_alive()
            os.write(writer, b"key")
            assert wakeup.wait(2, active=False)
            assert os.read(fd, 3) == b"key"
        finally:
            os.close(writer)
            wakeup.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Requires the Windows wait API")
def test_windows_wait_wakes_for_background_work_and_console_input(monkeypatch):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    console = kernel.CreateEventW(None, False, False, None)
    assert console
    # Simulate console readiness with a real waitable Win32 handle so the
    # test also works in CI with redirected stdin.
    monkeypatch.setattr(kernel, "GetStdHandle", Mock(return_value=console))
    monkeypatch.setattr(kernel, "GetConsoleMode", Mock(return_value=True))
    key_ready = threading.Event()
    monkeypatch.setattr(msvcrt, "kbhit", key_ready.is_set)
    wakeup = app._TerminalWakeup()
    assert wakeup._native_event
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            wait = worker.submit(wakeup.wait, 2, active=False)
            wakeup.notify()
            assert wait.result(timeout=1) is False

            wait = worker.submit(wakeup.wait, 2, active=False)
            key_ready.set()
            kernel.SetEvent(console)
            assert wait.result(timeout=1) is True
    finally:
        wakeup.close()
        kernel.CloseHandle(console)
