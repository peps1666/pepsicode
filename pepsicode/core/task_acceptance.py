"""Validated task acceptance conditions shared by tools and persistence."""

from __future__ import annotations

from pathlib import Path

ALLOWED_CRITERION_FIELDS = frozenset({"id", "kind", "path", "text", "argv", "input_id", "purpose"})
_KINDS = frozenset({"file_exists", "file_contains", "file_absent", "file_unchanged", "command"})
_REL_ERR = "criterion paths must be relative to the workspace"


def normalize_relative_path(path: object, *, cwd: str | Path | None = None) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError(_REL_ERR)
    candidate = Path(path.strip())
    if candidate.is_absolute() or candidate.drive:
        if cwd is None:
            raise ValueError(_REL_ERR)
        try:
            normalized = candidate.resolve().relative_to(Path(cwd).resolve()).as_posix()
        except (OSError, ValueError):
            raise ValueError(_REL_ERR) from None
        if not normalized or normalized == "." or ".." in Path(normalized).parts:
            raise ValueError(_REL_ERR)
        return normalized
    if ".." in candidate.parts:
        raise ValueError(_REL_ERR)
    normalized = candidate.as_posix()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized or normalized == ".":
        raise ValueError(_REL_ERR)
    return normalized


def validate_criteria(criteria, *, cwd: str | Path | None = None):
    if not isinstance(criteria, list) or len(criteria) > 32:
        raise ValueError("criteria must be an array of at most 32 conditions")
    result, ids = [], set()
    for item in criteria:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise ValueError("each criterion needs a non-empty id")
        key = item["id"].strip()
        if key in ids:
            raise ValueError(f"criterion IDs must be unique (duplicate: {key!r})")
        ids.add(key)
        kind = item.get("kind")
        if kind not in _KINDS:
            raise ValueError(
                "criterion kind must be file_exists, file_contains, file_absent, file_unchanged, or command"
            )
        if extra := set(item) - ALLOWED_CRITERION_FIELDS:
            extra_s = ", ".join(sorted(extra))
            if kind == "command" and "command" in extra and "argv" not in item:
                raise ValueError(
                    f"command criterion needs 'argv' (an array of strings, not 'command'); unknown criterion field(s): {extra_s}"
                )
            raise ValueError(
                f"unknown criterion field(s): {extra_s}; allowed fields: {', '.join(sorted(ALLOWED_CRITERION_FIELDS))}"
            )
        normalized = {"id": key, "kind": kind}
        for field in ("input_id", "purpose"):
            if field in item:
                if not isinstance(item[field], str) or not item[field].strip():
                    raise ValueError(f"criterion {field} must be non-empty text")
                normalized[field] = item[field]
        if kind.startswith("file_"):
            normalized["path"] = normalize_relative_path(item.get("path"), cwd=cwd)
            if kind == "file_contains":
                if not isinstance(item.get("text"), str) or not item["text"]:
                    raise ValueError("file_contains needs non-empty text")
                normalized["text"] = item["text"]
        else:
            argv = item.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
                raise ValueError("command criterion needs a literal argv array")
            normalized["argv"] = argv
        result.append(normalized)
    return result


def validate_requirements(value, *, cwd: str | Path | None = None):
    if not isinstance(value, dict) or set(value) - {"artifacts", "behavior", "source"}:
        raise ValueError("task_requirements supports artifacts and behavior")
    if not isinstance(value.get("behavior", False), bool):
        raise ValueError("behavior must be boolean")
    artifacts, source = value.get("artifacts", []), value.get("source", "caller")
    if source not in {"caller", "user"}:
        raise ValueError("structured requirements source must be caller or user")
    if not isinstance(artifacts, list) or len(artifacts) > 32:
        raise ValueError("artifacts must be an array of at most 32 relative paths")
    return {
        "artifacts": list(dict.fromkeys(normalize_relative_path(p, cwd=cwd) for p in artifacts)),
        "behavior": value.get("behavior", False),
        "source": source,
    }
