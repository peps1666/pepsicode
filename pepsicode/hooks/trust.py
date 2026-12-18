from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pepsicode.config import PEPSI_CODE_DIR

HOOK_TRUST_PATH = PEPSI_CODE_DIR / "hook-trust.json"


def hook_file_fingerprint(path: str | Path) -> str:
    candidate = Path(path).resolve()
    return hashlib.sha256(str(candidate).encode("utf-8") + b"\0" + candidate.read_bytes()).hexdigest()


class HookTrustStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = HOOK_TRUST_PATH if path is None else Path(path)
        self._trusted = self._load()

    def _load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        trusted = data.get("trusted", {}) if isinstance(data, dict) else {}
        return {str(k): str(v) for k, v in trusted.items()} if isinstance(trusted, dict) else {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "trusted": self._trusted}, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def is_trusted(self, path: str | Path) -> bool:
        candidate = str(Path(path).resolve())
        try:
            return self._trusted.get(candidate) == hook_file_fingerprint(candidate)
        except OSError:
            return False

    def trust(self, path: str | Path) -> None:
        self._trusted[str(Path(path).resolve())] = hook_file_fingerprint(path)
        self._save()
