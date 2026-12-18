"""Resolve the version covered by a delivered task's acceptance evidence."""

from __future__ import annotations

import re
from pathlib import Path

_DELIVERED_STATUSES = {"local", "delivered"}
_MERGE_RE = re.compile(
    r"合并\s*PR|合并到主分支|合入主分支|上线生产|部署生产|\b(?:merge\s+(?:the\s+)?(?:pr|pull\s+request)|deploy\s+to\s+prod(?:uction)?)\b",
    re.I,
)
_PR_RE = re.compile(
    r"(?:提交|创建|发起|提一个|开一个)\s*PR\b|\b(?:open|create|submit)\s+(?:a\s+)?(?:pr|pull\s+request)\b",
    re.I,
)


def delivered_acceptance_root(session, task, scope):
    if session is None or not task:
        return None, None, None
    state = (getattr(session, "task_control", None) or {}).get("orchestration") or {}
    revision = (task["id"], task["revision"])
    integrations = [
        r for r in (state.get("integrations") or {}).values() if (r.get("task_id"), r.get("revision")) == revision
    ]
    deliveries = [
        r for r in (state.get("deliveries") or {}).values() if (r.get("task_id"), r.get("revision")) == revision
    ]
    if not integrations and not deliveries:
        return None, None, None
    if not integrations:
        return (
            None,
            None,
            "A delivery exists but its integration record is missing; re-integrate and deliver the current version",
        )
    latest = None
    for record in integrations:
        if latest is None or (record.get("created_at") or 0.0) >= (latest.get("created_at") or 0.0):
            latest = record
    int_dels = [r for r in deliveries if r.get("integration_id") == latest["integration_id"]]
    if not any(r.get("status") in _DELIVERED_STATUSES for r in int_dels):
        return None, None, "The latest integration for this task is not delivered yet; deliver it before acceptance"
    if any(r.get("status") == "uncertain" for r in int_dels):
        return (
            None,
            None,
            "An external delivery for this integration has an uncertain outcome; reconcile it before acceptance",
        )
    delivery_target = (task.get("requirements") or {}).get("delivery_target")
    objective_text = "\n".join([task.get("objective", ""), *(task.get("instructions") or [])])
    if delivery_target == "merge_or_deploy" or _MERGE_RE.search(objective_text):
        if not any(
            r.get("status") == "delivered"
            and (
                (r.get("external_refs") or {}).get("merged") is True
                or (r.get("external_refs") or {}).get("deployed") is True
            )
            for r in int_dels
        ):
            return (
                None,
                None,
                "Creating a pull request or local branch does not satisfy a merge or deployment objective",
            )
    elif (delivery_target == "pull_request" or _PR_RE.search(objective_text)) and not any(
        r.get("kind") == "pull_request"
        and r.get("status") == "delivered"
        and (r.get("external_refs") or {}).get("pr_number")
        for r in int_dels
    ):
        return None, None, "This task requires a delivered pull request before completion"
    from pepsicode.orchestration.integration import validate_integration

    try:
        record = validate_integration(session, scope, latest["integration_id"])
    except (ValueError, PermissionError, RuntimeError) as error:
        return None, None, f"The delivered version could not be revalidated: {error}"
    if record.get("state") != "accepted" or not (record.get("acceptance") or {}).get("valid"):
        return None, None, "The delivered version changed after delivery; re-integrate, re-verify and deliver again"
    checkout = Path(record["worktree"])
    if not checkout.is_dir():
        return None, None, "The delivered integration checkout is missing; re-integrate and deliver again"
    return checkout, record.get("head_sha"), None
