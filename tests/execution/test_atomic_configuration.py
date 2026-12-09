from pathlib import Path

import pytest

from pepsicode import config


@pytest.mark.parametrize("kind", ["mcp_servers", "mcp_tokens"])
def test_failed_mcp_publication_keeps_previous_json_and_removes_tempfile(tmp_path, monkeypatch, kind):
    target = tmp_path / "config.json"
    original = b'{"previous": true}\n'
    target.write_bytes(original)
    attempts = []

    def fail_replace(source, destination):
        temporary = Path(source)
        assert temporary.parent == target.parent
        assert temporary != target and temporary.is_file()
        assert destination == target
        attempts.append(temporary)
        raise OSError("publication failed")

    monkeypatch.setattr(config.os, "replace", fail_replace)
    with pytest.raises(OSError, match="publication failed"):
        if kind == "mcp_servers":
            monkeypatch.setattr(config, "PEPSI_CODE_MCP_PATH", target)
            config.save_scoped_mcp_servers("user", {"example": {"command": "example"}})
        else:
            monkeypatch.setattr(config, "PEPSI_CODE_MCP_TOKENS_PATH", target)
            config.save_mcp_tokens({"example": "test-token"})

    assert len(attempts) == 1
    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]
