"""Governance audit tools for dependency direction and sink rule checks."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from pepsicode.execution.filesystem import FILES

_AREA_MAP = {
    ("port", "port_entry"): "port_entry",
    ("wrap", "src"): "wrap_src",
    ("wrap", "config"): "wrap_config",
    ("business", "src"): "business_src",
    ("business", "config"): "business_config",
    ("test", "src"): "test_src",
    ("test", "config"): "test_config",
}

IMPORT_RULES = {
    "port_entry": None,
    "wrap_src": {"port_entry", "wrap_config", "wrap_src"},
    "wrap_config": set(),
    "business_src": {"wrap_src", "business_config", "business_src"},
    "business_config": set(),
    "test_src": {"business_src", "test_config", "test_src"},
    "test_config": set(),
}

CONFIG_IMPORT_LAST = True


@dataclass
class DependencyEdge:
    source: str
    target: str
    is_config: bool = False


@dataclass
class AuditResult:
    passed: bool
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dependency_graph: list[DependencyEdge] = field(default_factory=list)
    sinks: dict[str, list[str]] = field(default_factory=dict)

    def summary(self) -> str:
        status = (
            "✓ PASSED - All governance rules satisfied"
            if self.passed
            else f"✗ FAILED - {len(self.violations)} violation(s) found"
        )
        lines = ["Governance Audit Result", "=" * 50, "", status, ""]
        for title, items in (("Violations:", self.violations), ("Warnings:", self.warnings)):
            if items:
                lines.extend([title, *(f"  {i}. {item}" for i, item in enumerate(items, 1)), ""])
        if self.dependency_graph:
            lines.append(f"Dependencies: {len(self.dependency_graph)} edges")
        if self.sinks:
            lines.extend(["", "Sink files:"])
            for area, sinks in self.sinks.items():
                lines.append(f"  {area}: {len(sinks)} sink(s)")
                lines.extend(f"    - {s}" for s in sinks[:5])
                if len(sinks) > 5:
                    lines.append(f"    ... and {len(sinks) - 5} more")
        return "\n".join(lines)


def extract_imports(file_path: Path) -> list[tuple[str, bool]]:
    if not file_path.exists():
        return []
    try:
        tree = ast.parse(FILES.read_text(file_path), filename=str(file_path))
    except (SyntaxError, UnicodeDecodeError):
        return []
    imports: list[tuple[str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((a.name, "config" in a.name.lower()) for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.module, "config" in node.module.lower()))
    return imports


def resolve_import_to_file(import_module: str, source_file: Path, pkg_root: Path) -> Path | None:
    module_path = import_module.replace(".", "/")
    for base in (pkg_root, source_file.parent):
        for candidate in (base / f"{module_path}.py", base / module_path / "__init__.py"):
            if candidate.exists():
                return candidate
    return None


def detect_file_area(file_path: Path, pkg_root: Path) -> str | None:
    try:
        parts = file_path.relative_to(pkg_root).parts
    except ValueError:
        return None
    return _AREA_MAP.get((parts[0], parts[1])) if len(parts) >= 2 else None


def audit_dependency_directions(pkg_root: Path) -> AuditResult:
    result = AuditResult(passed=True)
    for source_file in pkg_root.rglob("*.py"):
        source_area = detect_file_area(source_file, pkg_root)
        if source_area is None:
            continue
        source_rel = str(source_file.relative_to(pkg_root))
        last_import_is_config = False
        for import_module, is_config in extract_imports(source_file):
            target_file = resolve_import_to_file(import_module, source_file, pkg_root)
            if target_file is None:
                if source_area == "business_src":
                    result.violations.append(
                        f"business/src/ cannot import external libs: {source_rel} imports {import_module}"
                    )
                    result.passed = False
                continue
            target_area = detect_file_area(target_file, pkg_root)
            if target_area is None:
                continue
            target_rel = str(target_file.relative_to(pkg_root))
            result.dependency_graph.append(DependencyEdge(source=source_rel, target=target_rel, is_config=is_config))
            allowed = IMPORT_RULES.get(source_area)
            if allowed is not None and target_area not in allowed:
                result.violations.append(
                    f"Import rule violation: {source_area} → {target_area}\n"
                    f"  {source_rel} imports {target_rel}\n  Allowed: {allowed}"
                )
                result.passed = False
            if is_config:
                last_import_is_config = True
            elif last_import_is_config and CONFIG_IMPORT_LAST:
                result.warnings.append(f"Config import should come last: {source_rel} imports {import_module}")
    for cycle in _find_cycles(result.dependency_graph):
        result.violations.append(f"Dependency cycle detected: {' → '.join(cycle)}")
        result.passed = False
    return result


def audit_sink_rules(pkg_root: Path) -> AuditResult:
    result = AuditResult(passed=True)
    py_files = list(pkg_root.rglob("*.py"))
    files_by_area: dict[str, set[str]] = {}
    deps: dict[str, list[str]] = {}
    for source_file in py_files:
        src_rel = str(source_file.relative_to(pkg_root))
        if area := detect_file_area(source_file, pkg_root):
            files_by_area.setdefault(area, set()).add(src_rel)
        deps[src_rel] = [
            str(target.relative_to(pkg_root))
            for mod, _ in extract_imports(source_file)
            if (target := resolve_import_to_file(mod, source_file, pkg_root))
        ]
    sinks: dict[str, list[str]] = {}
    for area, area_files in files_by_area.items():
        imported = {t for src in area_files for t in deps.get(src, ()) if t in area_files}
        sinks[area] = sorted(area_files - imported)
    result.sinks = sinks
    business_sinks = sinks.get("business_src", [])
    if len(business_sinks) == 0:
        result.violations.append("business/src/ has ZERO sinks (circular dependency?)")
        result.passed = False
    elif len(business_sinks) > 1:
        result.violations.append(
            f"business/src/ has {len(business_sinks)} sinks (must be exactly 1)\n"
            f"  Sinks: {', '.join(business_sinks)}\n  Action: Split package"
        )
        result.passed = False
    business_files = files_by_area.get("business_src", set())
    for wrap_sink in sinks.get("wrap_src", []):
        if not any(wrap_sink in deps.get(bf, ()) for bf in business_files):
            result.warnings.append(f"wrap/src/ sink not used by business/src/: {wrap_sink}")
    return result


def _find_cycles(edges: list[DependencyEdge]) -> list[list[str]]:
    graph: dict[str, set[str]] = {}
    for edge in edges:
        graph.setdefault(edge.source, set()).add(edge.target)
        graph.setdefault(edge.target, set())
    cycles: list[list[str]] = []
    visited: set[str] = set()
    rec_stack: set[str] = set()
    path: list[str] = []

    def dfs(node: str) -> None:
        visited.add(node)
        rec_stack.add(node)
        path.append(node)
        for neighbor in graph.get(node, set()):
            if neighbor not in visited:
                dfs(neighbor)
            elif neighbor in rec_stack:
                cycles.append(path[path.index(neighbor) :] + [neighbor])
        path.pop()
        rec_stack.discard(node)

    for node in graph:
        if node not in visited:
            dfs(node)
    return cycles


def run_full_audit(pkg_root: Path) -> AuditResult:
    dep, sink = audit_dependency_directions(pkg_root), audit_sink_rules(pkg_root)
    return AuditResult(
        passed=dep.passed and sink.passed,
        violations=[*dep.violations, *sink.violations],
        warnings=[*dep.warnings, *sink.warnings],
        dependency_graph=list(dep.dependency_graph),
        sinks=dict(sink.sinks),
    )
