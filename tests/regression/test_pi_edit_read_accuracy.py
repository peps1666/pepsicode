import codecs
import json

import pytest

from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools import create_default_tool_registry
from pepsicode.tools.edit_file import edit_file_tool
from pepsicode.tools.patch_file import patch_file_tool
from pepsicode.tools.read_file import read_file_tool


@pytest.fixture
def local_tools(tmp_path):
    prompts = []

    def approve(request):
        prompts.append(request)
        return {"decision": "allow_once"}

    permissions = PermissionManager(str(tmp_path), prompt=approve)
    tools = ToolRegistry([edit_file_tool, patch_file_tool, read_file_tool])
    context = ToolContext(str(tmp_path), permissions=permissions)
    return lambda name, **kwargs: tools.execute(name, {"path": "foo.py", **kwargs}, context), prompts


def edit_arguments(tool, old, new, **kwargs):
    if tool == "patch_file":
        return {"replacements": [{"search": old, "replace": new, **kwargs}]}
    return {"old": old, "new": new, **kwargs}


@pytest.mark.parametrize("tool", ["edit_file", "patch_file"])
@pytest.mark.parametrize("fuzzy", [False, True])
def test_rejects_ambiguous_edits_with_line_numbers(tmp_path, local_tools, tool, fuzzy):
    execute, prompts = local_tools
    target = tmp_path / "foo.py"
    line = "print(“hello”)  " if fuzzy else 'print("hello")'
    before = f"{line}\n\n{line}\nlast\n{line}\n".encode()
    target.write_bytes(before)

    result = execute(tool, **edit_arguments(tool, 'print("hello")', 'print("world")'))

    assert not result.ok and result.status == "error"
    assert "Found 3 occurrences in foo.py (lines 1, 3, 5)" in result.output
    assert "replace_all=true" in result.output
    assert target.read_bytes() == before
    assert not prompts


@pytest.mark.parametrize("tool", ["edit_file", "patch_file"])
def test_fuzzy_match_preserves_bom_and_mixed_line_endings(tmp_path, local_tools, tool):
    execute, _ = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(codecs.BOM_UTF8 + "first  \nanswer = “ﬁne”—1\t\r\nprint(answer)  \nlast  \r\n".encode())
    result = execute(
        tool,
        **edit_arguments(tool, 'answer = "fine"-1\nprint(answer)', 'answer = "changed"\nshow(answer)'),
    )
    assert result.ok, result.output
    assert target.read_bytes() == codecs.BOM_UTF8 + b'first  \nanswer = "changed"\r\nshow(answer)\nlast  \r\n'


def test_fuzzy_partial_match_preserves_untouched_unicode_on_the_same_line(tmp_path, local_tools):
    execute, _ = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes("start cafe\u0301 and ‘ﬁne’ — end\n".encode())
    result = execute("edit_file", search="'fine'", replace="'changed'")
    assert result.ok, result.output
    assert target.read_bytes() == "start cafe\u0301 and 'changed' — end\n".encode()


@pytest.mark.parametrize("form", ["array", "json"])
def test_edit_batch_is_atomic_and_applies_original_disjoint_offsets(tmp_path, local_tools, form):
    execute, prompts = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(b"first\r\nkeep\nlast\n")
    edits = [{"oldText": "last", "newText": "end\nmore"}, {"search": "first", "replace": "begin\nmore"}]
    result = execute("edit_file", edits=json.dumps(edits) if form == "json" else edits)
    assert result.ok, result.output
    assert target.read_bytes() == b"begin\r\nmore\r\nkeep\nend\nmore\n"
    assert len(prompts) == 1


def test_single_edit_object_and_explicit_replace_all(tmp_path, local_tools):
    execute, _ = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(b"alpha\nalpha\n")
    result = execute("edit_file", edits={"old": "alpha", "new": "beta", "replace_all": True})
    assert result.ok, result.output
    assert target.read_bytes() == b"beta\nbeta\n"


@pytest.mark.parametrize(("tool", "field"), [("edit_file", "edits"), ("patch_file", "replacements")])
def test_overlapping_replacements_are_rejected_before_approval(tmp_path, local_tools, tool, field):
    execute, prompts = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(b"prefix and suffix\n")
    result = execute(
        tool, **{field: [{"search": "prefix and", "replace": "A"}, {"search": "and suffix", "replace": "B"}]}
    )
    assert not result.ok and result.status == "error" and "Overlapping" in result.output
    assert target.read_bytes() == b"prefix and suffix\n"
    assert not prompts


def test_patch_dependencies_keep_order_without_retargeting_other_edits(tmp_path, local_tools):
    execute, prompts = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(b"alpha\nlast\n")
    result = execute(
        "patch_file",
        replacements=[
            {"search": "alpha", "replace": "longer intermediate"},
            {"search": "intermediate", "replace": "result"},
            {"search": "last", "replace": "tail"},
        ],
    )
    assert result.ok, result.output
    assert target.read_bytes() == b"longer result\ntail\n"
    assert len(prompts) == 1

    result = execute(
        "patch_file",
        replacements=[
            {"search": "longer result", "replace": "created"},
            {"search": "created\ntail", "replace": "overwrite"},
            {"search": "tail", "replace": "new tail"},
        ],
    )
    assert not result.ok and "Overlapping" in result.output
    assert target.read_bytes() == b"longer result\ntail\n"
    assert len(prompts) == 1


@pytest.mark.parametrize("tool", ["edit_file", "patch_file"])
def test_noop_and_miss_do_not_publish_and_miss_shows_closest_line(tmp_path, local_tools, tool):
    execute, prompts = local_tools
    target = tmp_path / "foo.py"
    target.write_bytes(b"unrelated\nreturn total_count\nend\n")
    noop = execute(tool, **edit_arguments(tool, "return total_count", "return total_count"))
    miss = execute(tool, **edit_arguments(tool, "return total_counts", "return 0"))
    assert not noop.ok and noop.status == "error" and "No changes" in noop.output
    assert not miss.ok and miss.status == "error"
    assert "line 2: return total_count" in miss.output
    assert not prompts


def test_read_character_and_line_modes_stop_at_complete_line_boundaries(tmp_path, local_tools):
    execute, _ = local_tools
    (tmp_path / "foo.py").write_bytes(b"one\r\nlong_line\r\nthree\nlast")

    first = execute("read_file", limit=8)
    assert "LINES: 1-1 of 4" in first.output
    assert "TRUNCATED: yes - call read_file again with offset 4\none\n" in first.output
    hard_cut = execute("read_file", offset=4, limit=5)
    assert hard_cut.output.endswith("offset 9\nlong_")
    lines = execute("read_file", start_line=2, end_line=3)
    assert "LINES: 2-3 of 4" in lines.output
    assert lines.output.endswith("TRUNCATED: no\nlong_line\nthree\n")
    limited_lines = execute("read_file", start_line=2, end_line=4, limit=13)
    assert "LINES: 2-2 of 4" in limited_lines.output
    assert limited_lines.output.endswith("offset 14\nlong_line\n")
    assert not execute("read_file", start_line=3, end_line=2).ok


def test_minimal_core_and_discovery_and_lazy_defaults(tmp_path):
    minimal = create_default_tool_registry(str(tmp_path), {"toolLoading": "minimal"})
    lazy = create_default_tool_registry(str(tmp_path), {"toolLoading": "lazy"})
    override = create_default_tool_registry(str(tmp_path), {"toolLoading": "minimal", "toolCoreTools": []})
    try:
        always = {tool.name for tool in minimal.list() if tool.always_loaded} | {"search_tools"}
        assert set(minimal.loaded_tool_names()) == always | {
            "read_file",
            "write_file",
            "edit_file",
            "run_command",
            "grep_files",
            "list_files",
            "read_context_artifact",
            "ask_user",
            "exit_plan_mode",
            "load_skill",
        }
        assert set(override.loaded_tool_names()) == always
        assert {"read_context_artifact", "todo_write"} <= set(lazy.loaded_tool_names())
        assert minimal.execute("search_tools", {"query": "todo_write"}, ToolContext(str(tmp_path))).ok
        assert "todo_write" in minimal.loaded_tool_names()
        tools = minimal.model_tools([{"role": "assistant_tool_call", "toolName": "patch_file"}])
        assert "patch_file" in {tool.name for tool in tools}
    finally:
        for registry in (minimal, lazy, override):
            registry.dispose()
