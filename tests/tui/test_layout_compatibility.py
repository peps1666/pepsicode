from pepsicode.tui import chrome, diff_render, text_layout


def test_diff_renderers_keep_their_file_header_pairing_rules():
    lines = ["-old", "--- before", "+++ after", "+new"]

    tool_rows = chrome.style_diff_lines(lines)
    assert [chrome.strip_ansi(line) for line, _ in tool_rows] == lines
    assert [bg for _, bg in tool_rows] == [chrome.DIFF_DEL_BG, "", "", chrome.DIFF_ADD_BG]

    prompt = chrome.colorize_unified_diff_block("\n".join(lines))
    assert chrome.strip_ansi(prompt).splitlines() == ["-old", "+++ after", "--- before", "+new"]
    assert chrome.style_diff_lines is diff_render.style_diff_lines
    assert chrome.colorize_unified_diff_block is diff_render.colorize_unified_diff_block


def test_legacy_panel_wrap_keeps_hard_breaks():
    assert chrome.wrap_panel_body_line("abc def", 9) == ["abc d", "ef"]
    assert chrome.wrap_panel_body_line("abcdefgh", 9) == ["abcde", "fgh"]
    assert chrome.wrap_text("abc def", 5).splitlines() == ["abc", "def"]
    assert chrome.wrap_panel_body_line is text_layout.wrap_panel_body_line
