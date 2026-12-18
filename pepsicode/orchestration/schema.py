"""Validation for durable M1 state before a session is installed."""

from __future__ import annotations

import math

_WORK_STATES = {
    "queued",
    "starting",
    "stop_requested",
    "waiting_user",
    "result_ready",
    "blocked",
    "failed",
    "cancelled",
    "stale",
    "recovery_pending",
}
_INT_STATES = (
    "preparing",
    "integrating",
    "integrated",
    "conflict",
    "accepted",
    "acceptance_failed",
    "integration_failed",
    "stale",
    "pruned",
)


def _identity(value):
    return isinstance(value, str) and 0 < len(value) <= 128


def _rows(state, key):
    rows = state.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"Invalid persisted orchestration {key}")
    return rows


def _nonempty_strs(record, fields):
    return all(isinstance(record.get(f), str) and record.get(f) for f in fields)


def validate_orchestration(state):
    if not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1:
        raise ValueError("Unsupported orchestration state")
    if not {"work", "effects"} <= state.keys():
        raise ValueError("Missing orchestration work or launch effects")
    runs = state.get("runs", {})
    if not isinstance(runs, dict) or any(
        not _identity(tid)
        or not isinstance(run, dict)
        or not _identity(run.get("run_id"))
        or not _identity(run.get("session_id"))
        or run.get("mode") != "interactive"
        for tid, run in runs.items()
    ):
        raise ValueError("Invalid persisted orchestration run")
    attempts, traces = {}, set()
    for row in _rows(state, "work"):
        parent_call_id = row.get("parent_call_id")
        if (
            not all(
                _identity(row.get(f)) for f in ("work_id", "attempt_id", "trace_id", "task_id", "work_key", "digest")
            )
            or type(row.get("revision")) is not int
            or row["revision"] < 1
            or not isinstance(row.get("specification"), dict)
            or any(
                n in row["specification"] and not isinstance(row["specification"][n], str)
                for n in ("agent_type", "goal")
            )
            or not isinstance(row.get("state"), str)
            or row.get("state") not in _WORK_STATES
            or row["attempt_id"] in attempts
            or row["trace_id"] in traces
            or (parent_call_id is not None and not (isinstance(parent_call_id, str) and parent_call_id))
            or ("run_id" in row and row["run_id"] != runs.get(row["task_id"], {}).get("run_id"))
        ):
            raise ValueError("Invalid persisted Worker attempt")
        attempts[row["attempt_id"]] = row
        traces.add(row["trace_id"])
    effect_ids, claimed_attempts = set(), set()
    for row in _rows(state, "effects"):
        if (
            not _identity(row.get("effect_id"))
            or not _identity(row.get("attempt_id"))
            or row["attempt_id"] not in attempts
            or row["attempt_id"] in claimed_attempts
            or row["effect_id"] in effect_ids
            or row.get("kind") != "launch"
            or not isinstance(row.get("state"), str)
            or row.get("state") not in {"pending", "claimed", "settled", "recovery_pending"}
            or (row["state"] == "claimed" and not _identity(row.get("generation")))
        ):
            raise ValueError("Invalid persisted launch effect")
        effect_ids.add(row["effect_id"])
        claimed_attempts.add(row["attempt_id"])
    if claimed_attempts != attempts.keys():
        raise ValueError("An orchestration attempt is missing its launch effect")
    environments, work_ids = state.get("environments", {}), {r["work_id"] for r in attempts.values()}
    if not isinstance(environments, dict) or any(
        wid not in work_ids
        or not isinstance(rec, dict)
        or rec.get("state") not in ("prepare_pending", "preparing", "prepared", "prepare_failed", "pruned")
        or rec.get("isolation_requested") not in ("workspace", "hardened")
        or rec.get("isolation_effective") != (rec["isolation_requested"] if rec["state"] == "prepared" else None)
        or any(
            not isinstance(rec.get(f), str) for f in ("repository", "base_sha", "expected_head", "branch", "worktree")
        )
        or not isinstance(rec.get("directories"), dict)
        for wid, rec in environments.items()
    ):
        raise ValueError("Invalid persisted managed environment")
    receipts = state.get("dispatch_receipts", {})
    if not isinstance(receipts, dict) or any(
        not isinstance(k, str) or not _identity(aid) or aid not in attempts for k, aid in receipts.items()
    ):
        raise ValueError("Invalid persisted dispatch receipt")
    event_ids = set()
    for row in _rows(state, "events"):
        if (
            not _identity(row.get("event_id"))
            or not _identity(row.get("attempt_id"))
            or row["attempt_id"] not in attempts
            or row["event_id"] not in effect_ids
            or row["event_id"] in event_ids
            or not isinstance(row.get("state"), str)
            or row.get("state") not in {"pending", "delivered", "stale"}
        ):
            raise ValueError("Invalid persisted orchestration event")
        att = attempts[row["attempt_id"]]
        if (row.get("task_id"), row.get("revision")) != (att["task_id"], att["revision"]):
            raise ValueError("Orchestration event belongs to another task revision")
        event_ids.add(row["event_id"])
    budgets = state.get("budgets", {})
    if not isinstance(budgets, dict):
        raise ValueError("Invalid persisted orchestration budgets")
    for tid, b in budgets.items():
        if (
            not _identity(tid)
            or not isinstance(b, dict)
            or not isinstance(b.get("journal"), str)
            or type(b.get("max_requests")) is not int
            or b["max_requests"] < 1
            or not {"cost_limit", "deadline"} <= b.keys()
            or any(
                v is not None and (type(v) not in {int, float} or not math.isfinite(v) or v <= 0)
                for v in (b["cost_limit"], b["deadline"])
            )
        ):
            raise ValueError("Invalid persisted orchestration budget")
    _validate_candidates(state, work_ids)
    _validate_repairs(state, work_ids)
    _validate_integrations(state)
    _validate_deliveries(state)


def _validate_candidates(state, work_ids):
    if (candidates := state.get("candidates")) is None:
        return
    if not isinstance(candidates, dict) or any(
        wid not in work_ids
        or not isinstance(r, dict)
        or r.get("state") not in ("recorded", "stale")
        or type(r.get("revision")) is not int
        or r["revision"] < 1
        or not _nonempty_strs(r, ("attempt_id", "base_sha", "head_sha", "branch", "worktree"))
        for wid, r in candidates.items()
    ):
        raise ValueError("Invalid persisted candidate record")


def _validate_repairs(state, work_ids):
    if (repairs := state.get("repairs")) is None:
        return
    if not isinstance(repairs, dict) or any(
        wid not in work_ids
        or not isinstance(r, dict)
        or type(r.get("count")) is not int
        or r["count"] < 0
        or (r.get("last_fingerprint") is not None and not isinstance(r["last_fingerprint"], str))
        for wid, r in repairs.items()
    ):
        raise ValueError("Invalid persisted repair record")


def _validate_integrations(state):
    if (integrations := state.get("integrations")) is None:
        return
    if not isinstance(integrations, dict) or any(
        not _identity(iid)
        or not isinstance(r, dict)
        or r.get("state") not in _INT_STATES
        or not _nonempty_strs(r, ("task_id", "base_sha", "branch", "worktree"))
        or type(r.get("revision")) is not int
        or r["revision"] < 1
        or not isinstance(r.get("candidates"), list)
        or not isinstance(r.get("candidate_heads"), dict)
        or not isinstance(r.get("conflicts"), list)
        for iid, r in integrations.items()
    ):
        raise ValueError("Invalid persisted integration record")


def _validate_deliveries(state):
    if (deliveries := state.get("deliveries")) is None:
        return
    if not isinstance(deliveries, dict) or any(
        not _identity(did)
        or not isinstance(r, dict)
        or r.get("kind") not in ("local", "push", "pull_request")
        or r.get("status") not in ("pending", "local", "delivered", "uncertain", "failed")
        or not isinstance(r.get("attempts"), list)
        or not isinstance(r.get("external_refs"), dict)
        or not _identity(r.get("integration_id"))
        for did, r in deliveries.items()
    ):
        raise ValueError("Invalid persisted delivery record")
