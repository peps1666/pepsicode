from __future__ import annotations

import json

from pepsicode.config import PEPSI_CODE_DIR, PEPSI_CODE_HISTORY_PATH


def load_history_entries() -> list[str]:
    if not PEPSI_CODE_HISTORY_PATH.exists():
        return []
    try:
        parsed = json.loads(PEPSI_CODE_HISTORY_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    entries = parsed.get("entries", []) if isinstance(parsed, dict) else parsed
    return [str(e) for e in entries] if isinstance(entries, list) else []


def save_history_entries(entries: list[str]) -> None:
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)
    PEPSI_CODE_HISTORY_PATH.write_text(json.dumps({"entries": entries[-200:]}, indent=2) + "\n", encoding="utf-8")
