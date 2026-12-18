from pathlib import Path

from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext
from pepsicode.tools.patch_file import patch_file_tool
from pepsicode.tools.run_command import _build_execution_command, run_command_tool, split_command_line
from pepsicode.tools.write_file import write_file_tool


def test_split_command_line_supports_quotes() -> None:
    import os

    result = split_command_line("git commit -m 'hello world'")
    assert result[:3] == ["git", "commit", "-m"]
    # On Windows, shlex.split(posix=False) preserves the quotes around
    # the argument; on Unix, posix=True strips them.
    if os.name == "nt":
        assert result[3] == "'hello world'"
    else:
        assert result[3] == "hello world"


def test_write_file_tool_writes_after_review(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path), prompt=lambda request: {"decision": "allow_once"})
    result = write_file_tool.run(
        {"path": "demo.txt", "content": "hello"},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )

    assert result.ok is True
    assert (tmp_path / "demo.txt").read_text(encoding="utf-8") == "hello"


def test_patch_file_tool_applies_multiple_replacements(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path), prompt=lambda request: {"decision": "allow_once"})
    target = tmp_path / "demo.txt"
    target.write_text("hello world\nhello cc\n", encoding="utf-8")

    result = patch_file_tool.run(
        {
            "path": "demo.txt",
            "replacements": [
                {"search": "hello world", "replace": "hi world"},
                {"search": "hello cc", "replace": "hi cc"},
            ],
        },
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )

    assert result.ok is True
    assert "2 replacement" in result.output
    assert target.read_text(encoding="utf-8") == "hi world\nhi cc\n"


def test_build_execution_command_uses_cmd_for_windows_shell_builtins() -> None:
    command, args = _build_execution_command(
        "echo hello world",
        "echo",
        ["hello", "world"],
        use_shell=False,
        background_shell=False,
    )

    if __import__("os").name == "nt":
        assert command == "cmd"
        assert args[:3] == ["/d", "/s", "/c"]
        assert args[3] == "echo hello world"
    else:
        assert command == "echo"
        assert args == ["hello", "world"]


def test_run_command_tool_supports_echo_on_current_platform(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path), prompt=lambda request: {"decision": "allow_once"})
    result = run_command_tool.run(
        {"command": "echo hello"},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )

    assert result.ok is True
    assert "hello" in result.output.lower()


def test_run_command_deduplicates_repeated_executable_in_args_and_shell(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from pepsicode.execution import process as process_service

    recorded: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(process_service, "run", fake_run)
    ctx = ToolContext(cwd=str(tmp_path))

    # Duplicate executable in args[0] (common LLM mistake with "argv" wording).
    res1 = run_command_tool.run({"command": "python", "args": ["python", "-c", "print(1)"]}, ctx)
    assert res1.ok and recorded[-1] == ["python", "-c", "print(1)"]

    # Subcommand/flag placed inside command string while args is also supplied.
    res2 = run_command_tool.run({"command": "python -c", "args": ["print(2)"]}, ctx)
    assert res2.ok and recorded[-1] == ["python", "-c", "print(2)"]

    # Shell-routed command string with duplicated executable prefix.
    res3 = run_command_tool.run({"command": 'python python -c "import re; print(3)"'}, ctx)
    assert res3.ok and recorded[-1][-1] == 'python -c "import re; print(3)"'

    # Read-only commands like echo must NOT strip repeated tokens.
    res4 = run_command_tool.run({"command": "echo", "args": ["echo", "hi"]}, ctx)
    assert res4.ok and (
        "echo hi" in recorded[-1][-1] if recorded[-1][0] == "cmd" else recorded[-1] == ["echo", "echo", "hi"]
    )

    # Literal command_is_argv mode preserves argv verbatim without deduplication.
    res5 = run_command_tool.run(
        {"command": "python", "args": ["python", "-c", "print(5)"]},
        ToolContext(cwd=str(tmp_path), command_is_argv=True),
    )
    assert res5.ok and recorded[-1] == ["python", "python", "-c", "print(5)"]

    # If a local file literally named "python" exists, do not drop it as a duplicate prefix.
    (tmp_path / "python").write_text("print('script')\n", encoding="utf-8")
    res6 = run_command_tool.run({"command": "python", "args": ["python", "--flag"]}, ctx)
    assert res6.ok and recorded[-1] == ["python", "python", "--flag"]
