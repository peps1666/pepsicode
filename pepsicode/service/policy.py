"""Unattended (pre-authorization) policy for service mode."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from pepsicode.service.state import atomic_write_json, service_dir

POLICY_VERSION = 1
_REQUIRED_FIELDS = {
    "version",
    "user",
    "workspace",
    "allowed_paths",
    "allowed_tools",
    "allowed_commands",
    "network_targets",
    "limits",
    "external_actions",
    "expires_at",
}
_ALL_FIELDS = _REQUIRED_FIELDS | {"revoked", "revoked_at", "notes", "repositories"}
_LIMIT_FIELDS = {"max_cost_usd", "max_requests", "max_duration_seconds"}


class PolicyError(ValueError):
    """The policy document is malformed or semantically invalid."""


def policy_path(workspace: str | Path) -> Path:
    return service_dir(workspace) / "policy.json"


def _string_list(policy: dict, key: str) -> list[str]:
    vals = policy.get(key, [])
    if not isinstance(vals, list) or not all(isinstance(i, str) for i in vals):
        raise PolicyError(f"policy.{key} must be an array of strings")
    return vals


def validate_policy(policy: dict) -> dict:
    if not isinstance(policy, dict):
        raise PolicyError("policy must be an object")
    if unknown := set(policy) - _ALL_FIELDS:
        raise PolicyError(f"unknown policy fields: {', '.join(sorted(unknown))}")
    if missing := _REQUIRED_FIELDS - set(policy):
        raise PolicyError(f"missing policy fields: {', '.join(sorted(missing))}")
    if policy.get("version") != POLICY_VERSION:
        raise PolicyError(f"policy.version must be {POLICY_VERSION}")
    for key in ("user", "workspace", "expires_at"):
        if not isinstance(policy.get(key), str) or not policy[key].strip():
            raise PolicyError(f"policy.{key} must be a non-empty string")
    _parse_expires_at(policy["expires_at"])
    for key in ("allowed_paths", "allowed_tools", "allowed_commands", "network_targets", "external_actions"):
        _string_list(policy, key)
    limits = policy.get("limits")
    if not isinstance(limits, dict) or set(limits) - _LIMIT_FIELDS:
        raise PolicyError(f"policy.limits must be an object with fields: {', '.join(sorted(_LIMIT_FIELDS))}")
    for key, val in limits.items():
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
            raise PolicyError(f"policy.limits.{key} must be a positive number or null")
        if key == "max_requests" and not isinstance(val, int):
            raise PolicyError("policy.limits.max_requests must be an integer")
    if policy.get("revoked") is not None and type(policy.get("revoked")) is not bool:
        raise PolicyError("policy.revoked must be a boolean")
    if policy.get("repositories") is not None:
        _string_list(policy, "repositories")
    return policy


def _parse_expires_at(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise PolicyError("policy.expires_at must be an ISO-8601 timestamp") from error
    if parsed.tzinfo is None:
        raise PolicyError("policy.expires_at must include a timezone")
    return parsed


def load_policy(workspace: str | Path) -> dict | None:
    try:
        raw = json.loads(policy_path(workspace).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise PolicyError(f"policy.json is unreadable: {error}") from error
    return validate_policy(raw)


def save_policy(workspace: str | Path, policy: dict) -> dict:
    atomic_write_json(policy_path(workspace), validate_policy(policy))
    return policy


def revoke_policy(workspace: str | Path, *, when: datetime | None = None) -> dict | None:
    if (policy := load_policy(workspace)) is None:
        return None
    policy["revoked"], policy["revoked_at"] = True, (when or datetime.now(UTC)).isoformat(timespec="seconds")
    atomic_write_json(policy_path(workspace), policy)
    return policy


def policy_effective(policy: dict | None, *, now: datetime | None = None) -> tuple[bool, str]:
    if policy is None:
        return False, "no unattended policy is configured"
    try:
        validate_policy(policy)
    except PolicyError as error:
        return False, str(error)
    if policy.get("revoked"):
        return False, f"policy revoked at {policy.get('revoked_at', 'unknown time')}"
    if _parse_expires_at(policy["expires_at"]) <= (now or datetime.now(UTC)):
        return False, f"policy expired at {policy['expires_at']}"
    return True, ""


def _matches_prefix(text: str, prefixes: list[str]) -> bool:
    return any(text == p or text.startswith(p + " ") for v in prefixes if (p := v.strip()))


def _allowed_roots(policy: dict, *, include_workspace: bool = False) -> list[Path]:
    roots = [Path(r).resolve() for r in policy.get("allowed_paths", []) if r.strip()]
    return [Path(policy["workspace"]).resolve(), *roots] if include_workspace else roots


def _matches_network_target(url: str, targets: list[str]) -> bool:
    clean = url.strip()
    parsed = urlsplit(clean)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for raw in targets:
        if not (entry := raw.strip()):
            continue
        if entry.startswith(("http://", "https://")):
            if clean == entry or clean.startswith(entry.rstrip("/") + "/") or clean.startswith(entry + "?"):
                return True
        elif entry.startswith("*."):
            suf = entry[2:].lower()
            if host == suf or host.endswith("." + suf):
                return True
        else:
            low = entry.lower()
            if host == low or (parsed.port and f"{host}:{parsed.port}" == low):
                return True
    return False


def _command_candidates(command: str, argv: list[str] | None) -> list[str]:
    cands = [command.strip()] if command and command.strip() else []
    if argv:
        items = [str(p) for p in argv]
        stem, name = Path(items[0]).stem, Path(items[0]).name
        cands.extend([" ".join([stem, *items[1:]]), " ".join([name, *items[1:]]), " ".join(items)])
        if stem.lower().startswith("python"):
            cands.append(" ".join(["python", *items[1:]]))
    return list(dict.fromkeys(s for c in cands if (s := c.strip())))


def evaluate_request(policy: dict | None, request: dict) -> str:
    effective, _ = policy_effective(policy)
    if not effective or policy is None:
        return "ask"
    kind = str(request.get("kind", ""))
    text = "\n".join([str(request.get("summary", "")), *(str(i) for i in request.get("details", []) or [])])
    meta = request.get("metadata") or {}
    allowed_tools = [t.strip() for t in policy.get("allowed_tools", []) if t.strip()]
    tool = meta.get("tool") or request.get("tool")
    if tool and allowed_tools and not _matches_prefix(str(tool), allowed_tools):
        return "ask"
    if kind == "command":
        cands = _command_candidates(meta.get("command", text.strip()), meta.get("argv"))
        if not cands or not any(_matches_prefix(c, policy.get("allowed_commands", [])) for c in cands):
            return "ask"
        if (cwd_raw := meta.get("cwd")) and not any(
            Path(str(cwd_raw)).resolve().is_relative_to(r) for r in _allowed_roots(policy, include_workspace=True)
        ):
            return "ask"
        return "allow"
    if kind in {"path", "edit"}:
        target = Path(meta.get("target", text.strip())).resolve()
        return "allow" if any(target.is_relative_to(r) for r in _allowed_roots(policy)) else "ask"
    if kind == "network":
        raw_url = str(meta.get("target") or meta.get("url") or text).strip()
        url = raw_url.splitlines()[0].strip() if raw_url else ""
        return "allow" if _matches_network_target(url, policy.get("network_targets", [])) else "ask"
    if kind in {"mcp", "external"}:
        raw_target = str(meta.get("target") or "").strip()
        t_line = raw_target.splitlines()[0].strip() if raw_target else ""
        if op := meta.get("operation"):
            ext = policy.get("external_actions", [])
            if not (_matches_prefix(str(op), ext) or (t_line and _matches_prefix(f"{op} {t_line}", ext))):
                return "ask"
            if t_line.startswith(("http://", "https://")) and not _matches_network_target(
                t_line, policy.get("network_targets", [])
            ):
                return "ask"
            return "allow"
        if tool:
            return (
                "allow"
                if (
                    _matches_prefix(str(tool), policy.get("allowed_tools", []))
                    or _matches_prefix(str(tool), policy.get("external_actions", []))
                )
                else "ask"
            )
    return "ask"


def check_policy_checkpoint(policy: dict | None, **context) -> None:
    effective, reason = policy_effective(policy)
    if not effective or policy is None:
        raise PermissionError(f"Unattended policy is not effective: {reason}")
    if not context:
        return
    allowed_tools = [t.strip() for t in policy.get("allowed_tools", []) if t.strip()]
    if (tool := context.get("tool")) and allowed_tools and not _matches_prefix(str(tool), allowed_tools):
        raise PermissionError(f"Tool '{tool}' is outside unattended policy allowed_tools")
    kind = context.get("kind")
    if kind in {"path", "edit"} and context.get("path"):
        target = Path(str(context["path"])).resolve()
        internal = Path(policy["workspace"]).resolve() / ".pepsi-code"
        if not target.is_relative_to(internal) and not any(target.is_relative_to(r) for r in _allowed_roots(policy)):
            raise PermissionError(f"Path '{target}' is outside unattended policy allowed_paths")
    if kind == "command":
        cands = _command_candidates(str(context.get("command") or ""), context.get("argv"))
        if cands and not any(_matches_prefix(c, policy.get("allowed_commands", [])) for c in cands):
            raise PermissionError(f"Command '{cands[0]}' is outside unattended policy allowed_commands")
        if context.get("path") and not any(
            Path(str(context["path"])).resolve().is_relative_to(r)
            for r in _allowed_roots(policy, include_workspace=True)
        ):
            raise PermissionError(
                f"Command cwd '{Path(str(context['path'])).resolve()}' is outside unattended policy scope"
            )
    if kind == "network" and context.get("url"):
        url = str(context["url"]).splitlines()[0].strip()
        if not _matches_network_target(url, policy.get("network_targets", [])):
            raise PermissionError(f"Network target '{url}' is outside unattended policy network_targets")
        if context.get("mutating") and (act := context.get("action")):
            ext = policy.get("external_actions", [])
            if not (_matches_prefix(str(act), ext) or _matches_prefix(f"{act} {url}", ext)):
                raise PermissionError(f"External action '{act}' is outside unattended policy external_actions")
    if (
        kind == "external"
        and (act := context.get("action"))
        and not _matches_prefix(str(act), policy.get("external_actions", []))
    ):
        raise PermissionError(f"External action '{act}' is outside unattended policy external_actions")
