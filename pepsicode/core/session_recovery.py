"""Encode session records, recover persisted state, and revalidate acceptance proofs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pepsicode.core.git_meta import _GIT_SHA

if TYPE_CHECKING:
    from pepsicode.core.session import SessionData


def recover_session(data: dict[str, Any], *, head_reader: Callable[[Path], str | None]) -> SessionData:
    from pepsicode.core.session import SessionData, SessionMetadata

    metadata = SessionMetadata(**data.get("metadata", {}))
    from pepsicode.core.session_tree import validate_tree
    from pepsicode.core.task_control import validate_control

    validate_tree(data.get("tree", {}))
    validate_control(data.get("task_control", {}))
    control = data.get("task_control", {})
    task = control.get("task")
    if task:
        from pepsicode.core.file_contract import migrate_file_contract
        from pepsicode.orchestration.reporting import restore_worker_output

        migrate_file_contract(task)
        restore_worker_output(control)
    _revalidate_task_proof(data, control, head_reader)
    session = SessionData(
        session_id=data["session_id"],
        created_at=data["created_at"],
        updated_at=data["updated_at"],
        workspace=data["workspace"],
        messages=data.get("messages", []),
        transcript_entries=data.get("transcript_entries", []),
        history=data.get("history", []),
        permissions_summary=data.get("permissions_summary", {}),
        skills=data.get("skills", []),
        mcp_servers=data.get("mcp_servers", []),
        permission_mode=data.get("permission_mode", "default"),
        access_mode={
            "trust_commands": "auto",
            "default": "ask",
        }.get(data.get("access_mode", "auto"), data.get("access_mode", "auto")),
        profile=data.get("profile", "default"),
        plan_file_path=data.get("plan_file_path"),
        model_settings=data.get("model_settings", {}),
        verification_state=data.get("verification_state"),
        execution_state=data.get("execution_state"),
        task_control=control,
        loaded_tools=data.get("loaded_tools")
        if isinstance(data.get("loaded_tools"), list) and all(isinstance(x, str) for x in data["loaded_tools"])
        else None,
        tree=data.get("tree", {}),
        parent_session_id=data.get("parent_session_id"),
        parent_entry_id=data.get("parent_entry_id"),
        metadata=metadata,
    )
    session.agent_traces.restore(data.get("agent_traces", {}))
    if session.agent_traces.has_records() and session.execution_state:
        from pepsicode.execution.runtime import recover_execution_calls

        unresolved = recover_execution_calls(session.workspace, session.execution_state)
        session.execution_state["unknown_trace_ids"] = sorted(
            {item["trace_id"] for item in unresolved if item.get("trace_id")}
        )
    return session


def _revalidate_task_proof(data, control, head_reader):
    task = control.get("task")
    current_proof = False
    if task and task.get("status") == "complete":
        proof = task.get("acceptance") or {}
    else:
        proof = {}
    if proof.get("kind") == "worker_reports":
        from pepsicode.orchestration.reporting import worker_report_only, worker_results

        workers = worker_results(control, task)
        current_proof = bool(
            proof.get("valid")
            and proof.get("task_revision") == task["revision"]
            and worker_report_only(task)
            and bool(workers)
            and workers == proof.get("workers")
            and all(w["state"] == "result_ready" for w in workers)
        )
    elif task and task.get("status") == "complete":
        from pepsicode.core.workspace_state import digest, task_paths, workspace_state

        # Acceptance rooted at a delivered integration froze the digest of
        # that checkout, so the proof is rechecked against the delivered
        # version. If the checkout is gone the recorded digest can no
        # longer be reproduced and the main workspace comparison fails
        # conservatively.
        delivered = proof.get("delivered") or {}
        proof_workspace = data["workspace"]
        delivered_ok = True
        if delivered:
            checkout_path = delivered.get("checkout")
            expected_sha = delivered.get("head_sha")
            if (
                not isinstance(checkout_path, str)
                or not checkout_path
                or not Path(checkout_path).is_dir()
                or not isinstance(expected_sha, str)
                or not _GIT_SHA.fullmatch(expected_sha)
            ):
                delivered_ok = False
            else:
                proof_workspace = checkout_path
                delivered_ok = head_reader(Path(checkout_path)) == expected_sha
        try:
            current_proof = bool(
                delivered_ok
                and proof.get("valid")
                and proof.get("task_revision") == task["revision"]
                and proof.get("criteria_digest") == digest(task["criteria"])
                and proof.get("workspace", {}).get("digest")
                == workspace_state(proof_workspace, include_paths=task_paths(task))["digest"]
            )
        except (OSError, ValueError):
            current_proof = False
    if task and task.get("status") == "complete" and not current_proof:
        # Retain archived evidence verbatim; it has no proof for the current workspace.
        task["legacy_evidence"] = task.get("evidence", [])
        task.update(status="incomplete", evidence=[], assurance="needs_recheck")


def _has_recoverable_content(session: SessionData, *, include_service: bool = True) -> bool:
    """Do not create blank sessions, but keep unfinished work and archived branches."""

    def conversation_message(message: Any) -> bool:
        if not isinstance(message, dict) or message.get("internal") or message.get("role") not in {"user", "assistant"}:
            return False
        content = message.get("displayContent", message.get("content"))
        return bool(content.strip()) if isinstance(content, str) else bool(content)

    if any(conversation_message(message) for message in session.messages):
        return True
    if any(
        conversation_message(node.get("message")) for node in session.tree.get("nodes", []) if isinstance(node, dict)
    ):
        return True
    if any(
        entry.get("kind") == "user" and str(entry.get("body", "")).strip()
        for entry in session.transcript_entries
        if isinstance(entry, dict)
    ):
        return True
    # The QQ bridge stores the session ID immediately after creation and must
    # be able to resume it after a restart even before the first message.
    if (
        session.execution_state
        or session.agent_traces.has_records()
        or (session.plan_file_path and (not session._default_plan_start or Path(session.plan_file_path).is_file()))
        or (include_service and session.profile != "default")
    ):
        return True
    if session.verification_state and (
        session.verification_state.get("pending") or session.verification_state.get("last_report")
    ):
        return True

    def populated(value: Any) -> bool:
        if isinstance(value, dict):
            return any(populated(item) for key, item in value.items() if key != "version")
        if isinstance(value, (list, tuple)):
            return any(populated(item) for item in value)
        return bool(value)

    return populated(session.task_control)


def serialize_session(session: SessionData, traces_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "workspace": session.workspace,
        "messages": session.messages,
        "transcript_entries": session.transcript_entries,
        "history": session.history,
        "permissions_summary": session.permissions_summary,
        "skills": session.skills,
        "mcp_servers": session.mcp_servers,
        "permission_mode": session.permission_mode,
        "access_mode": session.access_mode,
        "profile": session.profile,
        "plan_file_path": session.plan_file_path,
        "model_settings": session.model_settings,
        "verification_state": session.verification_state,
        "execution_state": session.execution_state,
        "task_control": session.task_control,
        "agent_traces": traces_payload,
        "loaded_tools": session.loaded_tools,
        "tree": session.tree,
        "parent_session_id": session.parent_session_id,
        "parent_entry_id": session.parent_entry_id,
        "metadata": {
            "session_id": session.metadata.session_id,
            "created_at": session.metadata.created_at,
            "updated_at": session.metadata.updated_at,
            "first_message": session.metadata.first_message,
            "last_message": session.metadata.last_message,
            "message_count": session.metadata.message_count,
            "workspace": session.metadata.workspace,
            "has_visible_content": session.metadata.has_visible_content,
        },
    }
