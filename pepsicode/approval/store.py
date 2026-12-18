"""Persistent + session + turn caches for approval decisions."""

from __future__ import annotations

import json
import os
import sys
import warnings
from pathlib import Path
from typing import Any

from pepsicode.approval.types import ApprovalDecision, ApprovalKind, ApprovalOutcome
from pepsicode.atomic_io import atomic_write_json
from pepsicode.config import PEPSI_CODE_PERMISSIONS_PATH

_PERSIST_FIELDS = (
    ("allowed_directory_prefixes", "allowedDirectoryPrefixes", True),
    ("denied_directory_prefixes", "deniedDirectoryPrefixes", True),
    ("allowed_command_patterns", "allowedCommandPatterns", False),
    ("denied_command_patterns", "deniedCommandPatterns", False),
    ("allowed_edit_patterns", "allowedEditPatterns", True),
    ("denied_edit_patterns", "deniedEditPatterns", True),
    ("allowed_mcp_tools", "allowedMcpTools", False),
    ("denied_mcp_tools", "deniedMcpTools", False),
)

_KIND_STORES = {
    ApprovalKind.PATH: (
        "session_allowed_paths",
        "session_denied_paths",
        "allowed_directory_prefixes",
        "denied_directory_prefixes",
    ),
    ApprovalKind.COMMAND: (
        "session_allowed_commands",
        "session_denied_commands",
        "allowed_command_patterns",
        "denied_command_patterns",
    ),
    ApprovalKind.EDIT: (
        "session_allowed_edits",
        "session_denied_edits",
        "allowed_edit_patterns",
        "denied_edit_patterns",
    ),
    ApprovalKind.MCP: ("session_allowed_mcp", "session_denied_mcp", "allowed_mcp_tools", "denied_mcp_tools"),
}


def _normalize_path(target_path: str) -> str:
    return str(Path(target_path).resolve())


def _is_within_directory(root: str, target: str) -> bool:
    try:
        resolved_target, resolved_root = Path(target).resolve(), Path(root).resolve()
        if sys.platform == "win32":
            target_str, root_str = str(resolved_target).lower(), str(resolved_root).lower()
            return target_str == root_str or target_str.startswith(root_str + os.sep)
        resolved_target.relative_to(resolved_root)
        return True
    except ValueError:
        return False


def _matches_directory_prefix(target_path: str, directories: set[str]) -> bool:
    return any(_is_within_directory(directory, target_path) for directory in directories)


class ApprovalStore:
    def __init__(self, workspace_root: str) -> None:
        self.workspace_root = _normalize_path(workspace_root)
        for attr in (
            "allowed_directory_prefixes",
            "denied_directory_prefixes",
            "allowed_command_patterns",
            "denied_command_patterns",
            "allowed_edit_patterns",
            "denied_edit_patterns",
            "allowed_mcp_tools",
            "denied_mcp_tools",
            "session_allowed_paths",
            "session_denied_paths",
            "session_allowed_commands",
            "session_denied_commands",
            "session_allowed_edits",
            "session_denied_edits",
            "session_allowed_mcp",
            "session_denied_mcp",
            "turn_allowed_edits",
        ):
            setattr(self, attr, set())
        self.turn_allow_all_edits: bool = False
        self._load()

    def begin_turn(self) -> None:
        self.turn_allowed_edits.clear()
        self.turn_allow_all_edits = False

    def end_turn(self) -> None:
        self.begin_turn()

    def lookup(self, kind: ApprovalKind, scope: str, *, intent: str = "") -> ApprovalOutcome | None:
        names = _KIND_STORES.get(kind)
        if not names:
            return None
        sess_allow, sess_deny, perm_allow, perm_deny = (getattr(self, n) for n in names)
        key = _normalize_path(scope) if kind in (ApprovalKind.PATH, ApprovalKind.EDIT) else scope
        if kind == ApprovalKind.PATH:
            if _is_within_directory(self.workspace_root, key):
                return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
            if key in sess_deny or _matches_directory_prefix(key, perm_deny):
                return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
            if key in sess_allow or _matches_directory_prefix(key, perm_allow):
                return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
            return None
        if key in sess_deny or key in perm_deny:
            return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
        if (
            key in sess_allow
            or key in perm_allow
            or (kind == ApprovalKind.EDIT and (key in self.turn_allowed_edits or self.turn_allow_all_edits))
        ):
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
        return None

    def record(self, kind: ApprovalKind, scope: str, outcome: ApprovalOutcome) -> None:
        decision = outcome.decision
        names = _KIND_STORES.get(kind)
        if decision == ApprovalDecision.ALLOW_ONCE or not names:
            return
        _, sess_deny, perm_allow, perm_deny = (getattr(self, n) for n in names)
        key = _normalize_path(scope) if kind in (ApprovalKind.PATH, ApprovalKind.EDIT) else scope
        persist_key = str(Path(key).parent) if kind == ApprovalKind.PATH else key
        if kind == ApprovalKind.EDIT and decision == ApprovalDecision.ALLOW_TURN:
            self.turn_allowed_edits.add(key)
        elif kind == ApprovalKind.EDIT and decision == ApprovalDecision.ALLOW_ALL_TURN:
            self.turn_allow_all_edits = True
        elif decision == ApprovalDecision.DENY_ONCE:
            sess_deny.add(key)
        elif decision == ApprovalDecision.ALLOW_ALWAYS:
            perm_allow.add(persist_key)
            self._persist()
        elif decision == ApprovalDecision.DENY_ALWAYS:
            perm_deny.add(persist_key)
            self._persist()

    def _load(self) -> None:
        store = _read_permission_store()
        for attr, key, is_path in _PERSIST_FIELDS:
            items = store.get(key, [])
            getattr(self, attr).update(_normalize_path(i) if is_path else i for i in items)

    def _persist(self) -> None:
        _write_permission_store({key: sorted(getattr(self, attr)) for attr, key, _ in _PERSIST_FIELDS})

    def get_summary_lines(self) -> list[str]:
        def _preview(items: set[str], limit: int, max_chars: int = 64) -> str:
            if not items:
                return "none"
            ordered = sorted(items)
            shown = [i if len(i) <= max_chars else i[: max_chars - 3] + "..." for i in ordered[:limit]]
            rem = len(ordered) - len(shown)
            return ", ".join(shown) + (f" (+{rem} more)" if rem > 0 else "")

        return [
            "extra allowed dirs: " + _preview(self.allowed_directory_prefixes, 3),
            "dangerous allowlist: " + _preview(self.allowed_command_patterns, 2, max_chars=48),
        ] + (["trusted edit targets: " + _preview(self.allowed_edit_patterns, 2)] if self.allowed_edit_patterns else [])


def _read_permission_store() -> dict[str, Any]:
    if not PEPSI_CODE_PERMISSIONS_PATH.exists():
        return {}
    try:
        data = json.loads(PEPSI_CODE_PERMISSIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        warnings.warn(f"Corrupted permissions file, resetting: {e}", stacklevel=2)
        return {}


def _write_permission_store(store: dict[str, Any]) -> None:
    PEPSI_CODE_PERMISSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(PEPSI_CODE_PERMISSIONS_PATH, store, ensure_ascii=True)
