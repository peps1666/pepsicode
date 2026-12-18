from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class SkillSummary:
    name: str
    description: str
    path: str
    source: str


@dataclass(slots=True)
class LoadedSkill(SkillSummary):
    content: str


def split_frontmatter(markdown: str) -> tuple[dict[str, str], str]:
    normalized = markdown.replace("\r\n", "\n")
    if not normalized.startswith("---\n") or (closing := normalized.find("\n---", 3)) == -1:
        return {}, normalized
    fields: dict[str, str] = {}
    for line in normalized[4:closing].split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped or line[:1].isspace():
            continue
        key, _, value = stripped.partition(":")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and value:
            fields[key] = value
    return fields, normalized[closing + 4 :].lstrip("\n")


def extract_description(markdown: str) -> str:
    fields, body = split_frontmatter(markdown)
    for key in ("description", "name"):
        if value := fields.get(key):
            return value.replace("`", "")
    for block in (b.strip() for b in body.split("\n\n") if b.strip()):
        if block.startswith("#"):
            continue
        for line in (p.strip() for p in block.split("\n")):
            if line and not line.startswith("#"):
                return line.replace("`", "")
    return "No description provided."


def extract_skill_name(markdown: str, fallback: str) -> str:
    declared = split_frontmatter(markdown)[0].get("name", "").strip()
    return declared if declared and _is_safe_skill_name(declared) else fallback


def _is_safe_skill_name(name: str) -> bool:
    return bool(
        name
        and name not in {".", ".."}
        and "/" not in name
        and "\\" not in name
        and ".." not in name
        and not Path(name).is_absolute()
    )


def _home_dir() -> Path:
    return Path.home()


def _skill_roots(cwd: str | Path) -> list[tuple[Path, str]]:
    base, home = Path(cwd), _home_dir()
    return [
        (base / ".pepsi-code" / "skills", "project"),
        (home / ".pepsi-code" / "skills", "user"),
        (base / ".claude" / "skills", "compat_project"),
        (home / ".claude" / "skills", "compat_user"),
        (base / ".agents" / "skills", "agents_project"),
        (home / ".agents" / "skills", "agents_user"),
    ]


def _read_skill(skill_path: Path, fallback_name: str, source: str) -> LoadedSkill:
    content = skill_path.read_text(encoding="utf-8")
    return LoadedSkill(
        name=extract_skill_name(content, fallback_name),
        description=extract_description(content),
        path=str(skill_path),
        source=source,
        content=content,
    )


def _list_skill_dirs(root: Path, source: str) -> list[LoadedSkill]:
    if not root.exists():
        return []
    return [
        _read_skill(sp, entry.name, source)
        for entry in root.iterdir()
        if entry.is_dir() and (sp := entry / "SKILL.md").exists()
    ]


def discover_skills(cwd: str | Path) -> list[SkillSummary]:
    by_name: dict[str, LoadedSkill] = {}
    for root, source in _skill_roots(cwd):
        for skill in _list_skill_dirs(root, source):
            by_name.setdefault(skill.name, skill)
    return [SkillSummary(s.name, s.description, s.path, s.source) for s in by_name.values()]


def load_skill(cwd: str | Path, name: str) -> LoadedSkill | None:
    normalized = name.strip()
    if not _is_safe_skill_name(normalized):
        return None
    roots = _skill_roots(cwd)
    for root, source in roots:
        if (sp := root / normalized / "SKILL.md").exists():
            return _read_skill(sp, normalized, source)
    for root, source in roots:
        for skill in _list_skill_dirs(root, source):
            if skill.name == normalized:
                return skill
    return None


def _managed_skill_root(scope: str, cwd: str | Path) -> Path:
    return (Path(cwd) if scope == "project" else _home_dir()) / ".pepsi-code" / "skills"


def install_skill(cwd: str | Path, source_path: str, name: str | None = None, scope: str = "user") -> dict[str, str]:
    source = Path(source_path)
    if not source.is_absolute():
        source = Path(cwd) / source
    if source.is_dir():
        skill_file, inferred_name = source / "SKILL.md", source.name
    else:
        skill_file = source if source.name == "SKILL.md" else source / "SKILL.md"
        inferred_name = skill_file.parent.name
    if not skill_file.exists():
        raise RuntimeError(f"No SKILL.md found in {source}")
    skill_name = (name or inferred_name).strip()
    if not skill_name:
        raise RuntimeError("Skill name cannot be empty.")
    target_dir = _managed_skill_root(scope, cwd) / skill_name
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(skill_file, target_dir / "SKILL.md")
    return {"name": skill_name, "targetPath": str(target_dir / "SKILL.md")}


def remove_managed_skill(cwd: str | Path, name: str, scope: str = "user") -> dict[str, object]:
    target_path = _managed_skill_root(scope, cwd) / name
    if not target_path.exists():
        return {"removed": False, "targetPath": str(target_path)}
    shutil.rmtree(target_path)
    return {"removed": True, "targetPath": str(target_path)}
