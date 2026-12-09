"""Transcript export goes through the workspace filesystem policy."""

import pytest

from pepsicode.cli.pipe_runner import _save_transcript_file
from pepsicode.permissions import PermissionManager
from pepsicode.tui.types import TranscriptEntry


def test_pipe_transcript_can_write_in_auto_mode(tmp_path):
    permissions = PermissionManager(str(tmp_path), mode="auto")
    output = "reports/transcript.txt"

    saved = _save_transcript_file(
        str(tmp_path), permissions, [TranscriptEntry(id=1, kind="user", body="Hello")], output
    )

    target = tmp_path / output
    assert saved == str(target)
    assert "Hello" in target.read_text(encoding="utf-8")


def test_pipe_transcript_cannot_replace_execution_journal(tmp_path):
    permissions = PermissionManager(str(tmp_path), mode="full_access")
    output = ".pepsi-code/executions/audit.jsonl"

    with pytest.raises(PermissionError, match="Execution journals"):
        _save_transcript_file(str(tmp_path), permissions, [], output)

    assert not (tmp_path / output).exists()
