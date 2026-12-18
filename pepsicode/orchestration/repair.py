"""Bounded repair for failed implementation attempts (M4 §20.1, B13)."""

from __future__ import annotations

import hashlib
import json

REPAIRABLE_CLASSES = ("code", "environment")
_KNOWN_CLASSES = frozenset((*REPAIRABLE_CLASSES, "permission", "budget", "transport", "unknown"))
_MARKERS = (
    ("permission", ("permission", "denied", "unauthorized", "approval", "policy")),
    ("budget", ("budget", "exhausted", "rate limit", "quota", "deadline")),
    ("transport", ("timeout", "connection", "network", "unreachable", "stream", "transport")),
    ("environment", ("no module named", "command not found", "pip", "npm err", "dependency", "environment", "venv")),
)


def settled_evidence(attempt) -> dict | None:
    summary = str(attempt.get("summary") or "")
    if not summary.startswith("{"):
        return None
    try:
        data = json.loads(summary.split("\n", 1)[0])
    except json.JSONDecodeError:
        return None
    return (
        data
        if isinstance(data, dict) and isinstance(data.get("class"), str) and data["class"] in _KNOWN_CLASSES
        else None
    )


def classify_failure(attempt) -> str:
    if (evidence := settled_evidence(attempt)) is not None:
        return str(evidence["class"])
    text = str(attempt.get("summary") or attempt.get("error") or "").lower()
    if not text:
        return "unknown"
    return next((cls for cls, markers in _MARKERS if any(m in text for m in markers)), "code")


def failure_fingerprint(attempt) -> str:
    if (evidence := settled_evidence(attempt)) is not None:
        data = {
            "work_key": attempt.get("work_key"),
            **{k: evidence[k] for k in ("stage", "class", "check") if evidence.get(k) is not None},
        }
    else:
        data = {k: attempt.get(k) for k in ("work_key", "outcome", "summary") if attempt.get(k) is not None}
    return hashlib.sha256(repr(data).encode("utf-8")).hexdigest()[:16]


def repair_state(state, work_id):
    return (state.get("repairs") or {}).get(work_id) or {"count": 0, "last_fingerprint": None}


def check_repair_allowed(state, work_id, attempt, *, max_attempts):
    record = repair_state(state, work_id)
    if record["count"] >= max_attempts:
        raise ValueError(
            f"This work item has reached the repair limit ({max_attempts} attempt(s)); a person decides the next step"
        )
    fingerprint = failure_fingerprint(attempt)
    if record["last_fingerprint"] == fingerprint:
        raise ValueError("The last repair produced the same failure (no progress); a person decides the next step")
    return fingerprint


def record_repair(state, work_id, fingerprint):
    repairs = state.setdefault("repairs", {})
    record = repairs.get(work_id) or {"count": 0, "last_fingerprint": None}
    repairs[work_id] = {"count": record["count"] + 1, "last_fingerprint": fingerprint}
