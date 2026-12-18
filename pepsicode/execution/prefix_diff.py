"""Content-free comparison of provider request components recorded in journals."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_PUBLIC_KEYS = frozenset(
    {
        "role",
        "content",
        "type",
        "text",
        "name",
        "input",
        "input_schema",
        "description",
        "tool_use_id",
        "id",
        "is_error",
        "properties",
        "required",
        "items",
    }
)


def first_difference(before: Any, after: Any, path: str = "") -> str | None:
    if type(before) is not type(after):
        return path or "$"
    if isinstance(before, dict):
        for key in list(before) + [k for k in after if k not in before]:
            label = key if key in _PUBLIC_KEYS else "key#" + hashlib.sha256(str(key).encode()).hexdigest()[:12]
            child = f"{path}.{label}" if path else label
            if key not in before or key not in after:
                return str(child)
            if (diff := first_difference(before[key], after[key], child)) is not None:
                return diff
        return None
    if isinstance(before, list):
        for idx, (left, right) in enumerate(zip(before, after)):
            if (diff := first_difference(left, right, f"{path}[{idx}]")) is not None:
                return diff
        return f"{path}[{min(len(before), len(after))}]" if len(before) != len(after) else None
    if before == after:
        return None
    if isinstance(before, str) and isinstance(after, str):
        offset = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        return f"{path}@char:{offset}"
    return path or "$"


def compare_bodies(before: dict[str, Any], after: dict[str, Any]) -> dict[str, str | None]:
    return {k: first_difference(before.get(k), after.get(k), k) for k in ("system", "tools", "messages")}


def message_change(before: dict[str, Any], after: dict[str, Any]) -> str:
    old, new = before.get("messages"), after.get("messages")
    if old == new:
        return "unchanged"
    if isinstance(old, list) and isinstance(new, list) and len(new) > len(old) and new[: len(old)] == old:
        return "appended"
    if isinstance(old, list) and isinstance(new, list) and old and len(new) >= len(old):
        a, b = old[-1], new[len(old) - 1]
        if old[:-1] == new[: len(old) - 1] and isinstance(a, dict) and isinstance(b, dict):
            ac, bc = a.get("content"), b.get("content")
            if (
                {k: v for k, v in a.items() if k != "content"} == {k: v for k, v in b.items() if k != "content"}
                and isinstance(ac, list)
                and isinstance(bc, list)
                and len(bc) > len(ac)
                and bc[: len(ac)] == ac
            ):
                return "extended_tail"
    return "changed"


def load_journals(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    files = [p for item in paths for p in (sorted(Path(item).glob("*.jsonl")) if Path(item).is_dir() else [Path(item)])]
    records = []
    for path in dict.fromkeys(p.resolve() for p in files):
        with path.open(encoding="utf-8") as stream:
            records.extend({**json.loads(line), "_journal": str(path)} for line in stream if line.strip())
    return sorted(records, key=lambda r: r.get("time", 0))


def _usage(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict) or "input_tokens" not in usage:
        return None
    read, write = usage.get("cache_read_tokens"), usage.get("cache_write_tokens")
    total = usage["input_tokens"] + (read or 0) + (write or 0)
    return {
        "input_total": total,
        "cache_read": read,
        "cache_write": write,
        "cache_read_ratio": read / total if read is not None and total else None,
        "cost_usd": None,
    }


def compare_prepared(records: Iterable[dict[str, Any]], *, include_cross_task: bool = False) -> list[dict[str, Any]]:
    records = list(records)
    if all(isinstance(r.get("time"), (int, float)) for r in records):
        records.sort(key=lambda r: r["time"])
    outcomes = {r.get("request_id"): r for r in records if r.get("event") in {"model/settled", "model/failed"}}
    prepared = [
        r
        for r in records
        if r.get("event") == "model/prepared"
        and isinstance(r.get("body"), dict)
        and not (
            (out := outcomes.get(r.get("request_id"), {})).get("event") == "model/failed"
            or (out.get("status") or 0) >= 400
        )
    ]
    positions = {id(r): i for i, r in enumerate(records)}
    result = []
    for a, b in zip(prepared, prepared[1:]):
        cross_task = a.get("task_id") != b.get("task_id")
        if cross_task and not include_cross_task:
            continue
        diffs, change = compare_bodies(a["body"], b["body"]), message_change(a["body"], b["body"])
        model_changed, endpoint_changed = (
            a["body"].get("model") != b["body"].get("model"),
            a.get("endpoint") != b.get("endpoint"),
        )
        intact = (
            not model_changed
            and not endpoint_changed
            and diffs["system"] is None
            and diffs["tools"] is None
            and change != "changed"
        )
        invalidates = (
            None
            if intact
            else "endpoint"
            if endpoint_changed
            else "model"
            if model_changed
            else (next((k for k in ("tools", "system", "messages") if diffs[k] is not None), "") or None)
        )
        outcome = outcomes.get(b.get("request_id"), {})
        result.append(
            {
                "before": a.get("request_id"),
                "after": b.get("request_id"),
                "task_id": b.get("task_id"),
                "cross_task": cross_task,
                "turn_boundary": a.get("_journal") != b.get("_journal"),
                "model_changed": model_changed,
                "endpoint_changed": endpoint_changed,
                "message_change": change,
                "differences": diffs,
                "prefix_intact": intact,
                "invalidates_from": invalidates,
                "prefix_breaks": [
                    {"reason": "tool-discovery", "added_count": e.get("added_count")}
                    for e in records[positions[id(a)] + 1 : positions[id(b)]]
                    if e.get("event") == "model/prefix-break"
                    and e.get("reason") == "tool-discovery"
                    and e.get("task_id") == b.get("task_id")
                ],
                "status": "settled" if outcome.get("event") == "model/settled" else "unknown",
                "usage": _usage(outcome.get("usage")),
            }
        )
    return result


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Compare adjacent recorded provider requests without printing their contents"
    )
    parser.add_argument("journals", type=Path, nargs="+")
    parser.add_argument("--include-cross-task", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            compare_prepared(load_journals(args.journals), include_cross_task=args.include_cross_task),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
