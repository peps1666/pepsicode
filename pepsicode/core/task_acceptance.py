"""Validated task acceptance conditions shared by tools and persistence."""

from __future__ import annotations

from pathlib import Path

ALLOWED_CRITERION_FIELDS = frozenset({"id", "kind", "path", "text", "argv", "input_id", "purpose"})


def normalize_relative_path(path: object, *, cwd: str | Path | None = None) -> str:
    """Validate and normalize a workspace-relative path.

    When ``cwd`` is supplied, an absolute path located inside ``cwd`` is
    normalized to a clean POSIX relative path instead of failing validation.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("criterion paths must be relative to the workspace")
    raw = path.strip()
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive:
        if cwd is None:
            raise ValueError("criterion paths must be relative to the workspace")
        try:
            root = Path(cwd).resolve()
            rel = candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            raise ValueError("criterion paths must be relative to the workspace") from None
        normalized = rel.as_posix()
        if not normalized or normalized == "." or ".." in Path(normalized).parts:
            raise ValueError("criterion paths must be relative to the workspace")
        return normalized
    if ".." in candidate.parts:
        raise ValueError("criterion paths must be relative to the workspace")
    normalized = candidate.as_posix()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized or normalized == ".":
        raise ValueError("criterion paths must be relative to the workspace")
    return normalized


def validate_criteria(criteria, *, cwd: str | Path | None = None):
    if not isinstance(criteria, list) or len(criteria) > 32:
        raise ValueError("criteria must be an array of at most 32 conditions")
    result = []
    ids = set()
    for item in criteria:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise ValueError("each criterion needs a non-empty id")
        key = item["id"].strip()
        if key in ids:
            raise ValueError(f"criterion IDs must be unique (duplicate: {key!r})")
        ids.add(key)
        kind = item.get("kind")
        if kind not in {"file_exists", "file_contains", "file_absent", "file_unchanged", "command"}:
            raise ValueError(
                "criterion kind must be file_exists, file_contains, file_absent, file_unchanged, or command"
            )
        extra = set(item) - ALLOWED_CRITERION_FIELDS
        if extra:
            if kind == "command" and "command" in extra and "argv" not in item:
                raise ValueError(
                    "command criterion needs 'argv' (an array of strings, not 'command'); "
                    f"unknown criterion field(s): {', '.join(sorted(extra))}"
                )
            raise ValueError(
                f"unknown criterion field(s): {', '.join(sorted(extra))}; "
                f"allowed fields: {', '.join(sorted(ALLOWED_CRITERION_FIELDS))}"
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
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            ):
                raise ValueError("command criterion needs a literal argv array")
            normalized["argv"] = argv
        result.append(normalized)
    return result


def validate_requirements(value, *, cwd: str | Path | None = None):
    if not isinstance(value, dict) or set(value) - {"artifacts", "behavior", "source"}:
        raise ValueError("task_requirements supports artifacts and behavior")
    if not isinstance(value.get("behavior", False), bool):
        raise ValueError("behavior must be boolean")
    artifacts = value.get("artifacts", [])
    if value.get("source", "caller") not in {"caller", "user"}:
        raise ValueError("structured requirements source must be caller or user")
    if not isinstance(artifacts, list) or len(artifacts) > 32:
        raise ValueError("artifacts must be an array of at most 32 relative paths")
    normalized_artifacts = [normalize_relative_path(path, cwd=cwd) for path in artifacts]
    return {
        "artifacts": list(dict.fromkeys(normalized_artifacts)),
        "behavior": value.get("behavior", False),
        "source": value.get("source", "caller"),
    }
