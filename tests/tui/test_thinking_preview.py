from __future__ import annotations

import re
from types import SimpleNamespace

from pepsicode.core.thinking_stats import (
    estimate_tokens,
    extract_thinking_milestones,
    format_duration,
    format_thinking_metrics,
    format_tok_per_sec,
    format_token_count,
    split_thinking_stages,
)
from pepsicode.server.thinking import ThinkingStream
from pepsicode.tui import app, chrome
from pepsicode.tui.chrome import string_display_width
from pepsicode.tui.input_parser import MouseEvent
from pepsicode.tui.state import _restore_transcript_entry
from pepsicode.tui.stream_renderer import _build_stream_transcript_lines, _render_activity_header
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import StreamToken

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _plain(
    entries: list[TranscriptEntry],
    *,
    cols: int = 80,
    expanded_groups: set[int] | None = None,
    expanded_thinking_stages: set[tuple[int, int]] | None = None,
    thinking_stage_rows: dict[int, tuple[int, int]] | None = None,
) -> str:
    lines = _build_stream_transcript_lines(
        entries,
        cols,
        expanded_groups=expanded_groups or set(),
        expanded_thinking_stages=expanded_thinking_stages or set(),
        thinking_stage_rows=thinking_stage_rows,
    )
    return "\n".join(_ANSI_RE.sub("", line) for line in lines)


def test_estimate_and_format_thinking_metrics():
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t ") == 0
    assert estimate_tokens("hello world") >= 2
    assert estimate_tokens("先检查目录结构再运行测试") > estimate_tokens("check dir")
    assert format_token_count(420, estimated=True) == "~420 tok"
    assert format_token_count(1250, estimated=False) == "1.3k tok"
    assert format_duration(59.96) == "1m 00s"
    assert format_duration(60.0) == "1m 00s"
    assert format_tok_per_sec(100, 0.1) is None
    assert format_tok_per_sec(200, 4.0, estimated=True) == "~50 tok/s"
    assert format_tok_per_sec(18, 4.0, estimated=False) == "4.5 tok/s"
    metrics = format_thinking_metrics(tokens=1200, elapsed_seconds=10.0, estimated=True)
    assert metrics == "10.0s · ~1.2k tok · 120 tok/s"


def test_extract_thinking_milestones_throttles_and_keeps_latest():
    text = "\n".join(
        [
            "### 1. 检查项目结构",
            "a" * 160,
            "",
            "**分析渲染瓶颈**",
            "b" * 160,
            "",
            "2. 设计三态折叠方案",
            "c" * 160,
            "",
            "### 4. 补齐单元测试",
            "d" * 60,
        ]
    )
    items = extract_thinking_milestones(text, max_items=3)
    assert len(items) == 3
    assert items == ["分析渲染瓶颈", "设计三态折叠方案", "4. 补齐单元测试"]


def test_extract_thinking_milestones_skips_code_fences_and_prose():
    text = "\n".join(
        [
            "### 1. 排查实现",
            "```python",
            "# TODO: code comment must not be a milestone",
            "- bullet inside fence",
            "```",
            "",
            "这是一段普通的思考正文，不应该被当成阶段里程碑。",
            "",
            "**但是**我觉得这里只是句首加粗，也不是独立标题。",
            "",
            "**验证最终修复**",
        ]
    )
    assert extract_thinking_milestones(text, max_items=5) == ["1. 排查实现", "验证最终修复"]


def test_split_thinking_stages_handles_headings_fences_preamble_and_plain_prose():
    structured = "\n".join(
        [
            "先快速回顾用户的核心诉求。",
            "补充一条前导说明。",
            "",
            "### 1. 检查入口文件",
            "查看 stream_renderer.py 里的思考渲染路径。",
            "```python",
            "# 代码块里的注释不能拆分阶段",
            "```",
            "",
            "**2. 设计按阶段展开方案**",
            "默认只渲染阶段标题，点击后展开该段正文。",
        ]
    )
    stages = split_thinking_stages(structured)
    assert [s.title for s in stages] == ["先快速回顾用户的核心诉求。", "1. 检查入口文件", "2. 设计按阶段展开方案"]
    assert "# 代码块里的注释不能拆分阶段" in stages[1].content
    assert "默认只渲染阶段标题" in stages[2].content

    plain_prose = "\n\n".join(
        [
            "第一段先排查桌面端的组件状态。" + "补充细节说明。" * 20,
            "第二段定位终端点击交互的实现方式。" + "补充终端行号投影细节。" * 20,
        ]
    )
    prose_stages = split_thinking_stages(plain_prose)
    assert len(prose_stages) == 2
    assert prose_stages[0].title == "第一段先排查桌面端的组件状态。"
    assert prose_stages[1].title == "第二段定位终端点击交互的实现方式。"
    assert prose_stages[0].content and prose_stages[1].content

    short = split_thinking_stages("先检查目录，再读取说明。")
    assert len(short) == 1
    assert short[0].title == "先检查目录，再读取说明。"
    assert short[0].content == ""


def test_thinking_stream_emits_timing_and_estimated_tokens():
    events: list[tuple[str, dict]] = []
    stream = ThinkingStream(lambda name, payload: events.append((name, payload)))
    stream.consume(StreamToken(type="thinking", content="先检查目录结构。"))
    stream.consume(StreamToken(type="thinking", content="再运行单元测试。"))
    stream.consume(StreamToken(type="text", content="OK"))

    assert [name for name, _ in events] == ["thinking/start", "thinking/delta", "thinking/delta", "thinking/end"]
    assert isinstance(events[0][1]["startedAt"], int)
    assert events[-1][1]["status"] == "completed"
    assert isinstance(events[-1][1]["durationMs"], int)
    assert events[-1][1]["estimatedTokens"] > 0


def test_tui_streaming_thinking_shows_only_stage_summaries_until_stage_is_expanded():
    long_body = "\n".join(
        [
            "### 1. 检查入口文件",
            "stage 1 secret reasoning line",
            "stage 1 second detail line",
            "",
            "### 2. 分析渲染瓶颈",
            "stage 2 secret reasoning line",
            "stage 2 second detail line",
        ]
    )
    entry = TranscriptEntry(id=1, kind="thinking", body=long_body, status="running", durationMs=2000)
    stage_rows: dict[int, tuple[int, int]] = {}
    rendered = _plain([entry], thinking_stage_rows=stage_rows)
    assert "✻ Thinking…" in rendered
    assert "2.0s" in rendered
    assert "2 stages" in rendered
    assert "▸ 1. 检查入口文件" in rendered
    assert "▸ 2. 分析渲染瓶颈" in rendered
    assert "stage 1 secret reasoning line" not in rendered
    assert "stage 2 secret reasoning line" not in rendered
    assert list(stage_rows.values()) == [(1, 0), (1, 1)]

    # Expanding stage 1 reveals only stage 1's reasoning body; stage 0 stays folded.
    expanded_stage_1 = _plain([entry], expanded_thinking_stages={(1, 1)})
    assert "▸ 1. 检查入口文件" in expanded_stage_1
    assert "▾ 2. 分析渲染瓶颈" in expanded_stage_1
    assert "stage 1 secret reasoning line" not in expanded_stage_1
    assert "stage 2 secret reasoning line" in expanded_stage_1


def test_tui_finished_activity_expansion_keeps_thinking_folded_by_stage_and_supports_clicking(monkeypatch, capsys):
    long_body = "\n".join(
        [
            "### 1. 定位问题",
            "stage 1 internal reasoning",
            "",
            "### 2. 制定修复方案",
            "stage 2 internal reasoning",
        ]
    )
    entries = [
        TranscriptEntry(id=1, kind="user", body="fix bug"),
        TranscriptEntry(id=2, kind="thinking", body=long_body, status=None, durationMs=3000),
        TranscriptEntry(id=3, kind="tool", toolName="read_file", status="success", body="ok"),
        TranscriptEntry(id=4, kind="assistant", body="All fixed."),
    ]
    # Expanding Activity reveals the stage outline only — never dumps all raw thinking at once.
    expanded_activity = _plain(entries, expanded_groups={2})
    assert "✻ Thought" in expanded_activity
    assert "▸ 1. 定位问题" in expanded_activity
    assert "▸ 2. 制定修复方案" in expanded_activity
    assert "stage 1 internal reasoning" not in expanded_activity
    assert "stage 2 internal reasoning" not in expanded_activity

    # Simulate clicking stage 0 in the live TUI screen.
    monkeypatch.setattr(app, "_get_terminal_size", lambda: (100, 30))
    monkeypatch.setattr(chrome, "_cached_terminal_size", lambda: (100, 30))
    args = SimpleNamespace(
        runtime={"model": "test-model"}, cwd="E:/Code/demo", permissions=SimpleNamespace(is_plan_mode=False)
    )
    state = app.ScreenState(transcript=entries, expanded_activity_groups={2})
    app._render_stream_screen(args, state)
    capsys.readouterr()
    stage_0_row = next(row for row, key in state.thinking_stage_rows.items() if key == (2, 0))

    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action=action, x=6, y=stage_0_row), lambda: None)
    assert state.expanded_thinking_stages == {(2, 0)}
    app._render_stream_screen(args, state)
    capsys.readouterr()
    screen_text = _ANSI_RE.sub("", "\n".join(state.frame_renderer._content))
    assert "stage 1 internal reasoning" in screen_text
    assert "stage 2 internal reasoning" not in screen_text

    # Clicking the same stage row again collapses it.
    stage_0_row_after = next(row for row, key in state.thinking_stage_rows.items() if key == (2, 0))
    assert stage_0_row_after == stage_0_row
    for action in ("press", "release"):
        app._handle_selection_event(state, MouseEvent(action=action, x=6, y=stage_0_row_after), lambda: None)
    assert state.expanded_thinking_stages == set()


def test_tui_cjk_stage_rows_and_expanded_body_respect_display_width():
    body = "\n".join(
        [
            "### 1. " + "中文阶段标题" * 10,
            "这是一段很长的中文详细思考内容，用来验证在窄终端展开后也不会超出显示列宽。",
        ]
    )
    entry = TranscriptEntry(id=1, kind="thinking", body=body, status="running", durationMs=2000)
    cols = 42
    lines = _build_stream_transcript_lines([entry], cols, expanded_thinking_stages={(1, 0)})
    assert all(string_display_width(line) <= cols for line in lines)


def test_tui_activity_header_shows_thinking_metrics_when_folded():
    entries = [
        TranscriptEntry(
            id=1,
            kind="thinking",
            body="Inspect the failure carefully and verify the patch behavior." * 4,
            durationMs=4000,
        ),
        TranscriptEntry(id=2, kind="assistant", body="Done."),
    ]
    folded = _plain(entries)
    assert "Activity" in folded
    assert "1 thought" in folded
    assert "4.0s" in folded
    assert "tok/s" in folded


def test_tui_activity_header_adapts_gracefully_at_80_columns():
    group = [
        TranscriptEntry(id=1, kind="tool", toolName="run_command", status="error", body="fail"),
        TranscriptEntry(id=2, kind="tool", toolName="read_file", status="success", body="ok"),
        TranscriptEntry(id=3, kind="tool", toolName="edit_file", status="success", body="ok"),
        TranscriptEntry(id=4, kind="thinking", body="检查复杂故障" * 80, durationMs=12400),
    ]
    header = _render_activity_header(group, expanded=False, cols=80)
    plain = _ANSI_RE.sub("", header)
    assert string_display_width(header) <= 80
    assert "12.4s" in plain
    assert "1 failed" in plain
    assert "ctrl+o" in plain


def test_tui_activity_header_omits_speed_when_timing_incomplete():
    entries = [
        TranscriptEntry(id=1, kind="thinking", body="a" * 400, durationMs=4000),
        TranscriptEntry(id=2, kind="thinking", body="b" * 1600, durationMs=None),
        TranscriptEntry(id=3, kind="assistant", body="Done."),
    ]
    folded = _plain(entries)
    assert "2 thoughts" in folded
    assert "tok" in folded
    assert "tok/s" not in folded
    assert "4.0s" not in folded


def test_tui_thinking_header_truncates_on_narrow_terminal():
    entry = TranscriptEntry(id=1, kind="thinking", body="x" * 800, status="running", durationMs=12000)
    rendered_lines = _plain([entry], cols=32).splitlines()
    assert string_display_width(rendered_lines[0]) <= 32


def test_extract_thinking_milestones_keeps_close_strong_headings():
    text = "\n".join(
        [
            "### 1. 检查入口",
            "x" * 45,
            "**2. 核对边界**",
            "y" * 45,
        ]
    )
    assert extract_thinking_milestones(text, max_items=3) == ["1. 检查入口", "2. 核对边界"]


def test_restore_transcript_entry_clears_stale_running_thinking_and_monotonic_start():
    restored = _restore_transcript_entry(
        {
            "id": 7,
            "kind": "thinking",
            "body": "interrupted thinking",
            "status": "running",
            "startedAt": 12345.67,
            "durationMs": None,
        }
    )
    assert restored.status is None
    assert restored.startedAt is None
