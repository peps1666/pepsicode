from __future__ import annotations

import json
from pathlib import Path

from pepsicode.context import history as history_module


def test_load_history_entries_supports_dict_and_list_formats(monkeypatch, tmp_path: Path) -> None:
    history_path = tmp_path / "history.json"
    monkeypatch.setattr(history_module, "PEPSI_CODE_DIR", tmp_path)
    monkeypatch.setattr(history_module, "PEPSI_CODE_HISTORY_PATH", history_path)

    assert history_module.load_history_entries() == []

    # Plain JSON array written by external / Rust clients must load without crashing.
    history_path.write_text(json.dumps(["first", "second", 3], ensure_ascii=False), encoding="utf-8")
    assert history_module.load_history_entries() == ["first", "second", "3"]

    # Standard Python format {"entries": [...]} round-trips via save_history_entries.
    history_module.save_history_entries(["one", "two"])
    assert history_module.load_history_entries() == ["one", "two"]

    # Malformed or non-list payloads fall back safely to an empty list.
    for raw in ("{invalid", '"scalar"', '{"entries": "not-a-list"}'):
        history_path.write_text(raw, encoding="utf-8")
        assert history_module.load_history_entries() == []
