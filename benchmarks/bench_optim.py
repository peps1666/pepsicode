"""Benchmark: scaling behavior with increasing session size."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
import time
from io import StringIO

sys.stdout.reconfigure(encoding="utf-8")

from pepsicode.tui.transcript import (
    TranscriptEntry,
    _compute_total_lines,
    _entry_cache,
    _line_count_cache,
    _render_transcript_lines,
    render_transcript,
)
from pepsicode.permissions import PermissionManager
from pepsicode.tui import app


def bench_stream(size: int, *, streaming: bool = False) -> None:
    state = app.ScreenState()
    args = SimpleNamespace(
        cwd=str(Path.cwd()),
        messages=[{"role": "user", "content": "Prompt"}],
        permissions=PermissionManager(str(Path.cwd())),
        context_manager=None,
        runtime=None,
    )
    for index in range(size):
        app._push_transcript_entry(
            state,
            kind="user" if index % 2 == 0 else "assistant",
            body=f"Entry {index} with **text** and `code`\nA second line.",
        )
    if streaming:
        body = "```python\n" + "".join(f"result_{index} = compute({index})  # result\n" for index in range(400))
        state.streaming_entry_id = app._push_transcript_entry(state, kind="assistant", body=body)
    # Exercise the frame diff and ANSI output without terminal transport noise.
    output = StringIO()
    with patch.object(app, "_get_terminal_size", return_value=(120, 40)), patch.object(sys, "stdout", output):
        app._render_stream_screen(args, state)
        start = time.thread_time()
        for index in range(120):
            if streaming:
                state.transcript[-1].body += "a" if index % 30 else "\nvalue = "
            elif index % 2:
                state.transcript_scroll_offset = min(20, state.transcript_total_lines - state.transcript_view_height)
            else:
                state.transcript_scroll_offset = 0
            app._render_stream_screen(args, state)
        cpu = (time.thread_time() - start) * 1000 / 120
    label = "400-line streaming code block" if streaming else f"{size} entries"
    print(f"  Stream TUI {label}: {cpu:.3f} ms/frame (thread CPU)")


for stream_size in (300, 500):
    bench_stream(stream_size)
bench_stream(2, streaming=True)

for size in [100, 500, 2000, 5000]:
    entries = []
    for i in range(size):
        if i % 3 == 0:
            entries.append(TranscriptEntry(id=i, kind="user", body=f"User message {i} with typical content"))
        elif i % 3 == 1:
            entries.append(
                TranscriptEntry(
                    id=i,
                    kind="assistant",
                    body="Here is a **response** with `code` and some longer text.\n- point 1\n- point 2\n- point 3",
                )
            )
        else:
            entries.append(
                TranscriptEntry(
                    id=i,
                    kind="tool",
                    body="file content line 1\nline 2\nline 3\nline 4\nline 5",
                    toolName="read_file",
                    status="success",
                )
            )

    # Warm cache
    _entry_cache.clear()
    _line_count_cache.clear()
    render_transcript(entries, 0, 30)

    N = 200

    # Old: render all then slice
    t0 = time.perf_counter()
    for _ in range(N):
        all_lines = _render_transcript_lines(entries)
        end_idx = len(all_lines)
        start_idx = max(0, end_idx - 30)
        _ = "\n".join(all_lines[start_idx:end_idx])
    ms_old = (time.perf_counter() - t0) / N * 1000

    # New: windowed
    t0 = time.perf_counter()
    for _ in range(N):
        _ = render_transcript(entries, 0, 30)
    ms_new = (time.perf_counter() - t0) / N * 1000

    total_lines = _compute_total_lines(entries)
    speedup = ms_old / ms_new if ms_new > 0 else 0
    print(f"  {size:5d} entries ({total_lines:6d} lines): OLD {ms_old:6.2f}ms  NEW {ms_new:6.2f}ms  => {speedup:.1f}x")
