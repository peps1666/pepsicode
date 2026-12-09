import subprocess
import sys

import pytest


@pytest.mark.parametrize("argv", [[], ["--help"], ["--version"], ["service", "--help"]])
def test_lightweight_cli_paths_skip_session_imports(argv):
    code = """
import sys
import pepsicode.main
if sys.argv[1:]:
    sys.argv.pop(0)
    sys.argv.insert(0, "pepsicode")
    try:
        pepsicode.main.main()
    except SystemExit as exc:
        assert exc.code == 0
"""
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", code, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    for module in ("tui.app", "tools.db_explorer", "hooks", "core.verification", "core.agent_loop"):
        assert f"pepsicode.{module}" not in result.stderr


def test_importing_one_public_tool_does_not_load_other_tool_modules():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pepsicode.tools import read_file_tool; "
            "assert read_file_tool.is_read_only; assert 'pepsicode.tools.db_explorer' not in sys.modules",
        ],
        check=True,
        timeout=30,
    )
