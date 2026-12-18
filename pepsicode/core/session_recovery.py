"""Encode session records, recover persisted state, and revalidate acceptance proofs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pepsicode.core.git_meta import _GIT_SHA

if TYPE_CHECKING:
    from pepsicode.core.session import SessionData


def _fields(s: str) -> tuple[str, ...]:
    return tuple(s.split())


_SESSION_FIELDS = _fields(
    "session_id created_at updated_at workspace messages transcript_entries history permissions_summary skills "
    "mcp_servers permission_mode access_mode profile plan_file_path model_settings verification_state "
    "execution_state task_control loaded_tools tree parent_session_id parent_entry_id"
)
_META_FIELDS = (
    "session_id",
    "created_at",
    "updated_at",
    "first_message",
    "last_message",
    "message_count",
    "workspace",
    "has_visible_content",
)


def recover_session(data: dict[str, Any], *, head_reader: Callable[[Path], str | None]) -> SessionData:
    from pepsicode.core.session import SessionData, SessionMetadata
    from pepsicode.core.session_tree import validate_tree
    from pepsicode.core.task_control import validate_control

    metadata = SessionMetadata(**data.get("metadata", {}))
    validate_tree(data.get("tree", {}))
    validate_control(data.get("task_control", {}))
    control = data.get("task_control", {})
    if task := control.get("task"):
        from pepsicode.core.file_contract import migrate_file_contract
        from pepsicode.orchestration.reporting import restore_worker_output

        migrate_file_contract(task)
        restore_worker_output(control)
    _revalidate_task_proof(data, control, head_reader)
    raw_access = data.get("access_mode", "auto")
    raw_tools = data.get("loaded_tools")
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
        access_mode={"trust_commands": "auto", "default": "ask"}.get(raw_access, raw_access),
        profile=data.get("profile", "default"),
        plan_file_path=data.get("plan_file_path"),
        model_settings=data.get("model_settings", {}),
        verification_state=data.get("verification_state"),
        execution_state=data.get("execution_state"),
        task_control=control,
        loaded_tools=raw_tools if isinstance(raw_tools, list) and all(isinstance(x, str) for x in raw_tools) else None,
        tree=data.get("tree", {}),
        parent_session_id=data.get("parent_session_id"),
        parent_entry_id=data.get("parent_entry_id"),
        metadata=metadata,
    )
    session.agent_traces.restore(data.get("agent_traces", {}))
    if session.agent_traces.has_records() and session.execution_state:
        from pepsicode.execution.runtime import recover_execution_calls

        unresolved = recover_execution_calls(session.workspace, session.execution_state)
        session.execution_state["unknown_trace_ids"] = sorted({i["trace_id"] for i in unresolved if i.get("trace_id")})
    return session


def _revalidate_task_proof(data, control, head_reader):
    task = control.get("task")
    if not task or task.get("status") != "complete":
        return
    proof, current_proof = task.get("acceptance") or {}, False
    if proof.get("kind") == "worker_reports":
        from pepsicode.orchestration.reporting import worker_report_only, worker_results

        workers = worker_results(control, task)
        current_proof = bool(
            proof.get("valid")
            and proof.get("task_revision") == task["revision"]
            and worker_report_only(task)
            and workers
            and workers == proof.get("workers")
            and all(w["state"] == "result_ready" for w in workers)
        )
    else:
        from pepsicode.core.workspace_state import digest, task_paths, workspace_state

        delivered, proof_ws, delivered_ok = proof.get("delivered") or {}, data["workspace"], True
        if delivered:
            checkout, sha = delivered.get("checkout"), delivered.get("head_sha")
            if (
                not isinstance(checkout, str)
                or not checkout
                or not Path(checkout).is_dir()
                or not isinstance(sha, str)
                or not _GIT_SHA.fullmatch(sha)
            ):
                delivered_ok = False
            else:
                proof_ws, delivered_ok = checkout, head_reader(Path(checkout)) == sha
        try:
            current_proof = bool(
                delivered_ok
                and proof.get("valid")
                and proof.get("task_revision") == task["revision"]
                and proof.get("criteria_digest") == digest(task["criteria"])
                and proof.get("workspace", {}).get("digest")
                == workspace_state(proof_ws, include_paths=task_paths(task))["digest"]
            )
        except (OSError, ValueError):
            current_proof = False
    if not current_proof:
        task["legacy_evidence"] = task.get("evidence", [])
        task.update(status="incomplete", evidence=[], assurance="needs_recheck")


def _has_recoverable_content(session: SessionData, *, include_service: bool = True) -> bool:
    def is_conv(msg: Any) -> bool:
        if not isinstance(msg, dict) or msg.get("internal") or msg.get("role") not in {"user", "assistant"}:
            return False
        c = msg.get("displayContent", msg.get("content"))
        return bool(c.strip()) if isinstance(c, str) else bool(c)

    if (
        any(is_conv(m) for m in session.messages)
        or any(is_conv(n.get("message")) for n in session.tree.get("nodes", []) if isinstance(n, dict))
        or any(
            e.get("kind") == "user" and str(e.get("body", "")).strip()
            for e in session.transcript_entries
            if isinstance(e, dict)
        )
        or session.execution_state
        or session.agent_traces.has_records()
        or (session.plan_file_path and (not session._default_plan_start or Path(session.plan_file_path).is_file()))
        or (include_service and session.profile != "default")
        or (
            session.verification_state
            and (session.verification_state.get("pending") or session.verification_state.get("last_report"))
        )
    ):
        return True

    def populated(v: Any) -> bool:
        if isinstance(v, dict):
            return any(populated(item) for k, item in v.items() if k != "version")
        return any(populated(item) for item in v) if isinstance(v, (list, tuple)) else bool(v)

    return populated(session.task_control)


def serialize_session(session: SessionData, traces_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **{k: getattr(session, k) for k in _SESSION_FIELDS},
        "agent_traces": traces_payload,
        "metadata": {k: getattr(session.metadata, k) for k in _META_FIELDS},
    }
