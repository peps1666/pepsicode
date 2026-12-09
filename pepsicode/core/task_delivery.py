"""Resolve the version covered by a delivered task's acceptance evidence."""

from __future__ import annotations

import re
from pathlib import Path

_DELIVERED_STATUSES = {"local", "delivered"}


def delivered_acceptance_root(session, task, scope):
    """Root parent acceptance at the task's delivered version when one exists.

    Returns ``(checkout, head_sha, problem)``. When the current task revision
    has a delivered integration whose record still validates (accepted,
    acceptance valid, clean checkout at the recorded HEAD, candidates intact),
    parent acceptance and required-artifact checks run against that checkout —
    the version actually delivered, not the orchestrator's working directory.

    A problem string means a delivery exists for the current revision but its
    recorded version can no longer be trusted (stale integration, failed or
    missing acceptance, unconfirmed delivery). Acceptance then fails with that
    reason instead of silently checking a different version; the coordinator
    must re-integrate, re-verify and deliver again.
    """
    if session is None or not task:
        return None, None, None
    state = (getattr(session, "task_control", None) or {}).get("orchestration") or {}
    revision = (task["id"], task["revision"])
    integrations = [
        record
        for record in (state.get("integrations") or {}).values()
        if (record.get("task_id"), record.get("revision")) == revision
    ]
    deliveries = [
        record
        for record in (state.get("deliveries") or {}).values()
        if (record.get("task_id"), record.get("revision")) == revision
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
    for record in integrations:  # insertion-ordered; a later record wins a timestamp tie
        if latest is None or (record.get("created_at") or 0.0) >= (latest.get("created_at") or 0.0):
            latest = record
    integration_deliveries = [
        record for record in deliveries if record.get("integration_id") == latest["integration_id"]
    ]
    if not any(record.get("status") in _DELIVERED_STATUSES for record in integration_deliveries):
        return None, None, "The latest integration for this task is not delivered yet; deliver it before acceptance"
    if any(record.get("status") == "uncertain" for record in integration_deliveries):
        return (
            None,
            None,
            "An external delivery for this integration has an uncertain outcome; reconcile it before acceptance",
        )
    delivery_target = (task.get("requirements") or {}).get("delivery_target")
    objective_text = "\n".join([task.get("objective", ""), *(task.get("instructions") or [])])
    if delivery_target == "merge_or_deploy" or re.search(
        r"合并\s*PR|合并到主分支|合入主分支|上线生产|部署生产|\b(?:merge\s+(?:the\s+)?(?:pr|pull\s+request)|deploy\s+to\s+prod(?:uction)?)\b",
        objective_text,
        re.I,
    ):
        if not any(
            record.get("status") == "delivered"
            and (
                (record.get("external_refs") or {}).get("merged") is True
                or (record.get("external_refs") or {}).get("deployed") is True
            )
            for record in integration_deliveries
        ):
            return (
                None,
                None,
                "Creating a pull request or local branch does not satisfy a merge or deployment objective",
            )
    elif delivery_target == "pull_request" or re.search(
        r"(?:提交|创建|发起|提一个|开一个)\s*PR\b|\b(?:open|create|submit)\s+(?:a\s+)?(?:pr|pull\s+request)\b",
        objective_text,
        re.I,
    ):
        if not any(
            record.get("kind") == "pull_request"
            and record.get("status") == "delivered"
            and (record.get("external_refs") or {}).get("pr_number")
            for record in integration_deliveries
        ):
            return None, None, "This task requires a delivered pull request before completion"
    from pepsicode.orchestration.integration import validate_integration

    try:
        record = validate_integration(session, scope, latest["integration_id"])
    except (ValueError, PermissionError, RuntimeError) as error:
        return None, None, f"The delivered version could not be revalidated: {error}"
    acceptance = record.get("acceptance") or {}
    if record.get("state") != "accepted" or not acceptance.get("valid"):
        return None, None, "The delivered version changed after delivery; re-integrate, re-verify and deliver again"
    checkout = Path(record["worktree"])
    if not checkout.is_dir():
        return None, None, "The delivered integration checkout is missing; re-integrate and deliver again"
    return checkout, record.get("head_sha"), None
