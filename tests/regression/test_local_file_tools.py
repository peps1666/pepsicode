from pathlib import Path

from pepsicode.agents.loader import get_default_loader
from pepsicode.agents.tool_filter import resolve_agent_tools
from pepsicode.execution.filesystem import FILES
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools.file_tree import file_tree_tool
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


def test_grep_prunes_ignored_dirs_and_does_not_observe_searches(tmp_path, monkeypatch):
    from pepsicode.tools import grep_files

    for name in ("node_modules", ".git", ".ruff_cache"):
        hidden = tmp_path / name
        hidden.mkdir()
        (hidden / "ignored.txt").write_text("needle", encoding="utf-8")
    subdir = tmp_path / "src"
    subdir.mkdir()
    (subdir / "match.txt").write_text("needle", encoding="utf-8")
    (tmp_path / "oversized.txt").write_bytes(b"needle" * 80)
    monkeypatch.setattr(grep_files, "MAX_FILE_BYTES", 32)

    orig_walk = grep_files.os.walk

    def check_walk(*args, **kwargs):
        for directory, dirs, files in orig_walk(*args, **kwargs):
            assert Path(directory).name not in grep_files.SKIP_DIRS
            yield directory, dirs, files

    monkeypatch.setattr(grep_files.os, "walk", check_walk)
    permissions = PermissionManager(str(tmp_path))
    registry = ToolRegistry([grep_files_tool])
    result = registry.execute("grep_files", {"pattern": "needle"}, ToolContext(str(tmp_path), permissions=permissions))

    assert result.ok
    assert result.output.splitlines() == ["src/match.txt:1:needle", "(1 file(s) skipped)"]
    assert permissions not in FILES._observed


def test_grep_reports_invalid_regex(tmp_path):
    result = ToolRegistry([grep_files_tool]).execute("grep_files", {"pattern": "["}, ToolContext(str(tmp_path)))
    assert not result.ok
    assert result.output.startswith("Invalid regex pattern: ")


def test_file_tree_counts_only_eligible_entries_and_never_enters_ignored_dirs(tmp_path, monkeypatch):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "inside.txt").touch()
    (tmp_path / "visible.txt").touch()
    orig_iterdir = Path.iterdir

    def check_iterdir(path):
        assert path.name not in {"node_modules", ".git"}
        return orig_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", check_iterdir)
    registry = ToolRegistry([file_tree_tool])
    context = ToolContext(str(tmp_path))
    result = registry.execute("file_tree", {}, context)
    assert result.ok and "Files: 1" in result.output and "Directories: 0" in result.output
    result = registry.execute("file_tree", {"show_hidden": True}, context)
    assert result.ok and "Files: 2" in result.output and "Directories: 1" in result.output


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
