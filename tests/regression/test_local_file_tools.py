from pepsicode.agents.loader import get_default_loader
from pepsicode.agents.tool_filter import resolve_agent_tools
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools.grep_files import grep_files_tool
from pepsicode.tools.read_file import read_file_tool
from pepsicode.tools.run_command import run_command_tool
from pepsicode.tools.task import _SUB_AGENT_TOOL_POOL
from pepsicode.tui.app import _summarize_tool_input


def test_grep_accepts_one_file_and_distinguishes_missing_paths(tmp_path):
    (tmp_path / "page.html").write_text("header\n<svg>\n", encoding="utf-8")
    (tmp_path / "other.html").write_text("<svg>\n", encoding="utf-8")
    registry = ToolRegistry([grep_files_tool])
    context = ToolContext(str(tmp_path))
    result = registry.execute("grep_files", {"pattern": "<svg>", "path": "page.html"}, context)
    assert result.ok and result.output == "page.html:2:<svg>"
    result = registry.execute("grep_files", {"pattern": "<svg>", "path": "missing.html"}, context)
    assert not result.ok and result.output == "Path does not exist: missing.html"


def test_literal_argv_and_character_units_are_discoverable():
    props = read_file_tool.input_schema["properties"]
    assert "0-based character offset" in props["offset"]["description"]
    assert all(token in props["limit"]["description"] for token in ("characters", "8000", "20000"))
    args = run_command_tool.input_schema["properties"]["args"]
    assert args["items"] == {"type": "string"}
    assert "Literal argv" in args["description"]
    assert "temporary script" in run_command_tool.description
    summary = _summarize_tool_input("run_command", {"command": "python", "args": ["-c", "print(42)"]})
    assert summary == "run_command python -c print(42)"


def test_delete_is_available_to_general_but_not_explore(tmp_path):
    for agent_type, allowed in (("general", True), ("explore", False)):
        definition = get_default_loader(tmp_path).get(agent_type)
        registry = resolve_agent_tools(_SUB_AGENT_TOOL_POOL, definition)
        assert (registry.find("delete_file") is not None) == allowed
