"""CJK text must stay intact through input parsing and prompt rendering."""

import pytest

from pepsicode.tui.chrome import string_display_width, strip_ansi
from pepsicode.tui.input import render_input_prompt
from pepsicode.tui.input_parser import TextEvent, parse_input_chunk


def _typed_text(chunk: str) -> list[str]:
    result = parse_input_chunk(chunk)
    assert result.rest == ""
    assert all(isinstance(event, TextEvent) for event in result.events)
    return [event.text for event in result.events]


def test_chinese_characters_are_not_split():
    assert _typed_text("你好") == ["你", "好"]
    assert string_display_width("你好") == 4


@pytest.mark.parametrize("text", ["Hello 世界", "测试123", "Python中文", "全角，标点！"])
def test_mixed_input_round_trips(text):
    assert "".join(_typed_text(text)) == text


@pytest.mark.parametrize("cursor", range(3))
def test_prompt_keeps_wide_characters_whole_at_every_cursor(cursor):
    visible = strip_ansi(render_input_prompt("你好", cursor))
    assert "你好" in visible


@pytest.mark.parametrize("cursor", range(11))
def test_narrow_prompt_viewport_never_cuts_a_wide_character(cursor):
    text = "中文输入法测试一二三四"
    width = 12
    visible = strip_ansi(render_input_prompt(text, cursor, width=width))
    assert string_display_width(visible) <= width
    assert "�" not in visible
    if cursor < len(text):
        assert text[cursor] in visible
