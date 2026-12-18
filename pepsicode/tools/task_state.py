"""Declare reviewable acceptance conditions against an exact current task revision."""

from __future__ import annotations

import copy
import json

from pepsicode.core.task_acceptance import normalize_relative_path, validate_criteria
from pepsicode.core.task_control import edit_control, is_continuation, snapshot
from pepsicode.execution.runtime import current_scope
from pepsicode.tooling import ToolDefinition, ToolResult, ToolStatus


def _validate(value):
    if not isinstance(value, dict):
        raise ValueError("task_state input must be a JSON object")
    action = value.get("action", "inspect")
    if action not in {"inspect", "define", "revise", "classify", "correct_files"}:
        raise ValueError("action must be inspect, define, revise, classify, or correct_files")
    if action == "inspect":
        return {"action": action}
    revision = value.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError(
            f"{action} requires an integer revision >= 1; inspect task_state to get the current task_id and revision"
        )
    kind = value.get("kind")
    if kind is not None and kind not in {"answer", "change", "operation"}:
        raise ValueError("kind must be answer, change, or operation")
    if action == "classify" and kind is None:
        raise ValueError("classify requires kind ('answer', 'change', or 'operation') and a reason")
    if action in {"revise", "classify", "correct_files"}:
        reason = value.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{action} requires a non-empty reason")
        if action == "revise" and (
            not isinstance(value.get("instruction_id"), str) or not value["instruction_id"].strip()
        ):
            raise ValueError("revise requires the latest human instruction_id and a non-empty reason")
    roles = value.get("file_roles", [])
    if not isinstance(roles, list) or len(roles) > 32:
        raise ValueError("file_roles must be an array of at most 32 corrections")
    from pepsicode.core.file_contract import ROLES

    for item in roles:
        if not isinstance(item, dict) or set(item) != {"path", "role"} or item["role"] not in ROLES:
            raise ValueError("file_roles entries require exact keys {'path', 'role'} with a known role")
        if not isinstance(item.get("path"), str) or not item["path"].strip():
            raise ValueError("file_roles path must be a non-empty string")
    if action == "correct_files" and not roles:
        raise ValueError("correct_files requires non-empty file_roles and a reason")
    raw_criteria = value.get("criteria", [])
    if not isinstance(raw_criteria, list) or len(raw_criteria) > 32:
        raise ValueError("criteria must be an array of at most 32 conditions")
    return {
        "action": action,
        "task_id": value.get("task_id"),
        "revision": revision,
        "kind": kind,
        "raw_criteria": raw_criteria,
        "instruction_id": value.get("instruction_id"),
        "reason": value.get("reason"),
        "file_roles": roles,
    }


def _run(value, context):
    if value["action"] in {"define", "revise", "classify", "correct_files"}:
        scope = getattr(context, "execution", None) or current_scope()
        if scope and scope.parent_task_id is not None:
            return ToolResult(
                False,
                "Sub-agents have a read-only view of the parent task and cannot modify task_state",
                status=ToolStatus.BLOCKED,
            )
        cwd = getattr(context, "cwd", None)
        try:
            criteria_input = validate_criteria(value["raw_criteria"], cwd=cwd)
            roles = [
                {"path": normalize_relative_path(item["path"], cwd=cwd), "role": item["role"]}
                for item in value["file_roles"]
            ]
        except ValueError as error:
            return ToolResult(False, str(error), status=ToolStatus.ERROR)
        try:
            with edit_control(context) as control:
                task = control.get("task")
                if not task:
                    raise ValueError("No active task in this session; inspect task_state before modifying acceptance")
                effective_task_id = value["task_id"] or task["id"]
                if (effective_task_id, value["revision"]) != (task["id"], task["revision"]):
                    last_input = task["inputs"][-1] if task.get("inputs") else None
                    raise ValueError(
                        "Stale task identity: "
                        f"current task_id={task['id']!r}, revision={task['revision']}, "
                        f"admitted_revision={task.get('admitted_revision', task['revision'])}, "
                        f"last_input_id={last_input!r}; "
                        f"got task_id={value['task_id']!r}, revision={value['revision']}. "
                        "Retry with the current task_id and revision."
                    )
                if task.get("admitted_revision") != task["revision"]:
                    raise ValueError(
                        "Wait for pending human instructions to be delivered before changing the contract "
                        f"(revision={task['revision']}, admitted_revision={task.get('admitted_revision')})"
                    )
                if value["action"] == "correct_files":
                    from pepsicode.core.file_contract import correct_file_roles

                    correct_file_roles(task, roles, reason=value["reason"], instruction_id=value["instruction_id"])
                    return ToolResult(True, json.dumps(task, ensure_ascii=False))
                classification = task.get("classification", {"locked": True})
                if task["kind"] == "answer" and classification.get("project_overview") and criteria_input:
                    raise PermissionError(
                        "A project overview does not require model-defined acceptance checks; answer from observed files"
                    )
                if value["kind"] == "answer" and task["kind"] != "answer":
                    if value["action"] != "classify" or classification.get("locked", True) or task["criteria"]:
                        raise PermissionError("The current actionable task cannot be downgraded to an answer")
                if value["kind"] not in {None, "answer"} and classification.get("read_only_request"):
                    raise PermissionError("The user's explain-only restriction cannot be expanded by classification")
                previous_kind = task["kind"]
                if value["kind"]:
                    task["kind"] = value["kind"]
                    if previous_kind != value["kind"]:
                        if value["kind"] == "answer":
                            task["required_artifacts"] = [
                                a for a in task.get("required_artifacts", []) if a["source"] != "inferred"
                            ]
                        task.setdefault("classification_history", []).append(
                            {"before": classification, "reason": value.get("reason"), "revision": task["revision"]}
                        )
                        task["classification"] = {
                            **classification,
                            "source": "model",
                            "kind": value["kind"],
                            "reason": value.get("reason"),
                        }
                        task["delivered_intent"] = copy.deepcopy(task["classification"])
                existing = {item["id"]: item for item in task["criteria"]}
                if value["action"] == "revise":
                    expected_input = task.get("last_delivered_input_id", task["inputs"][-1])
                    if (
                        not task["instructions"]
                        or value["instruction_id"] != expected_input
                        or task.get("criteria_revision") == task["revision"]
                    ):
                        raise PermissionError(
                            "Only a new accepted human instruction authorizes replacing acceptance conditions "
                            f"(expected instruction_id={expected_input!r}, criteria_revision={task.get('criteria_revision')}, revision={task['revision']})"
                        )
                    if is_continuation(task["instructions"][-1]):
                        raise PermissionError("A request to continue does not authorize discarding requirements")
                    task.setdefault("acceptance_changes", []).append(
                        {
                            "instruction_id": value["instruction_id"],
                            "instruction": task["instructions"][-1],
                            "before": task["criteria"],
                            "before_sources": copy.deepcopy(task.get("criterion_sources", {})),
                            "reason": value["reason"],
                        }
                    )
                    existing = {}
                for criterion in criteria_input:
                    already_defined = criterion["id"] in existing
                    if criterion.get("input_id", task["inputs"][-1]) not in task["inputs"]:
                        raise ValueError(
                            f"Criterion input_id {criterion.get('input_id')!r} must refer to an accepted task input "
                            f"(valid: {task['inputs']})"
                        )
                    if criterion["id"] in existing and existing[criterion["id"]] != criterion:
                        raise PermissionError(
                            f"Existing acceptance condition {criterion['id']!r} cannot be silently replaced; "
                            "use a distinct id to add a new check, or use revise after a new human instruction"
                        )
                    existing[criterion["id"]] = criterion
                    if not already_defined:
                        task.setdefault("criterion_sources", {})[criterion["id"]] = {
                            "source": "model",
                            "input_id": criterion.get("input_id", task["inputs"][-1]),
                            "purpose": criterion.get("purpose", criterion["id"]),
                        }
                criteria = list(existing.values())
                if previous_kind != task["kind"]:
                    task["revision"] += 1
                    task["admitted_revision"] = task["revision"]
                if previous_kind != task["kind"] or task["criteria"] != criteria:
                    if task.get("acceptance"):
                        task.setdefault("acceptance_history", []).append(
                            {"acceptance": task["acceptance"], "evidence": task.get("evidence", [])}
                        )
                    task.update(evidence=[], acceptance=None)
                task["criteria"] = criteria
                task["criteria_revision"] = task["revision"]
        except PermissionError as error:
            return ToolResult(False, str(error), status=ToolStatus.BLOCKED)
        except ValueError as error:
            return ToolResult(False, str(error), status=ToolStatus.ERROR)
    state = snapshot(context)
    task = state.get("task")
    view = (
        {
            **task,
            "pending_questions": [
                q for q in state.get("questions", []) if q["task_id"] == task["id"] and q["status"] == "pending"
            ],
        }
        if task
        else None
    )
    return ToolResult(True, json.dumps(view, ensure_ascii=False))


task_state_tool = ToolDefinition(
    name="task_state",
    description="Inspect task and classification. classify can correct an uncertain rule inference with a reason using exact id/revision, never downgrade a locked explicit action or expand explain-only restrictions. Include criteria in the same classify call to define acceptance, because changing kind advances the revision. Do not issue classify and define in the same model response. define adds acceptance to the current revision. Only a new accepted human instruction permits revise with instruction_id and reason. Never discard requirements on your own.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["inspect", "define", "revise", "classify", "correct_files"]},
            "file_roles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "role": {
                            "type": "string",
                            "enum": ["input", "output", "delete_target", "protected", "reference"],
                        },
                    },
                    "required": ["path", "role"],
                },
            },
            "instruction_id": {"type": "string"},
            "reason": {"type": "string"},
            "task_id": {"type": "string"},
            "revision": {"type": "integer"},
            "kind": {"type": "string", "enum": ["answer", "change", "operation"]},
            "criteria": {
                "type": "array",
                "description": "Acceptance criteria to add within this call, including when action is classify.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": ["file_exists", "file_contains", "file_absent", "file_unchanged", "command"],
                        },
                        "path": {"type": "string"},
                        "text": {"type": "string"},
                        "input_id": {"type": "string", "description": "Accepted user input this condition addresses"},
                        "purpose": {
                            "type": "string",
                            "description": "What this check can establish about the requested work",
                        },
                        "argv": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "kind"],
                },
            },
        },
    },
    validator=_validate,
    run=_run,
    affects_workspace=False,
    always_loaded=True,
)
