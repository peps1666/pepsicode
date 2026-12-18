from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from functools import wraps
from pathlib import Path

from pepsicode.core.acceptance_runner import evaluate_criterion, recheck_file_versions
from pepsicode.core.loop_engine import VerificationResult
from pepsicode.core.session_tree import current_session
from pepsicode.core.task_control import edit_control, pending_questions, snapshot
from pepsicode.core.task_delivery import _DELIVERED_STATUSES as _DELIVERED_STATUSES
from pepsicode.core.task_delivery import delivered_acceptance_root
from pepsicode.core.verification_discovery import is_docs_only_changes
from pepsicode.core.workspace_state import digest, summary, task_paths, workspace_state
from pepsicode.execution.filesystem import FILES
from pepsicode.execution.runtime import current_scope
from pepsicode.orchestration.reporting import worker_report_only, worker_results
from pepsicode.tooling import ToolContext
from pepsicode.tools.run_command import run_command_tool

_BEHAVIOR_UNVERIFIED = VerificationResult(
    False,
    "Behavior still lacks a targeted check",
    "Add a behavior command; static artifacts cannot prove this structured requirement.",
    status="failed",
    reason_code="behavior_unverified",
)


def _vr(
    reason: str, details: str = "", *, ok: bool = False, status: str = "failed", reason_code: str = "", state=None
) -> VerificationResult:
    return VerificationResult(ok, reason, details, status=status, reason_code=reason_code, state=state)


def _is_stale(task: dict, ref: tuple[str, int] | None) -> bool:
    return (task["id"], task["revision"]) != ref or task.get("admitted_revision") != task["revision"]


def _has_open_todos(control: dict, task_id: str) -> bool:
    return any(
        t.get("task_id") == task_id and t.get("required", True) and t["status"] != "completed"
        for t in control.get("todos", [])
    )


def _missing_artifact_result(task: dict, root: str, permissions, scope) -> VerificationResult | None:
    ctx = ToolContext(root, permissions=permissions, execution=scope)
    for artifact in task.get("required_artifacts", []):
        if FILES.snapshot(ctx, artifact["path"], observe=False).content is None:
            return _vr(
                f"Required artifact is absent: {artifact['path']}",
                "Create and inspect the requested artifact; unrelated existing files cannot substitute.",
                reason_code="missing_required_artifact",
            )
    return None


def settle_task_failure(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BaseException as error:
            if (perms := kwargs.get("permissions")) and hasattr(perms, "clear_task_grants"):
                perms.clear_task_grants()
            from pepsicode.cancellation import TurnCancelledError
            from pepsicode.execution.runtime import ModelRequestLimitError
            from pepsicode.llm.cost_tracker import BudgetExceededError

            with edit_control() as control:
                if task := control.get("task"):
                    scope = current_scope()
                    task["status"] = (
                        "unknown"
                        if scope and scope.has_unknown
                        else "budget_exhausted"
                        if isinstance(error, (BudgetExceededError, ModelRequestLimitError))
                        else "cancelled"
                        if isinstance(error, (TurnCancelledError, KeyboardInterrupt))
                        else "incomplete"
                    )
                    if isinstance(kwargs.get("runtime"), dict):
                        kwargs["runtime"]["_lastTask"] = json.loads(json.dumps(task))
            raise

    return wrapped


def _allows_conversational_answer_bypass(session):
    return session.profile == "qq_private"


class TaskVerifier:
    def __init__(self, project, runtime):
        self.project, self.runtime = project, runtime

    def _verify_worker_reports(self, session, task):
        with edit_control(session=session) as control:
            latest = control["task"]
            if _is_stale(latest, (task["id"], task["revision"])):
                return _vr("Task changed before Worker reports were collected", status="blocked")
            if (scope := current_scope()) and scope.has_unknown:
                return _vr("Reconcile unknown effects before reporting", status="blocked")
            if any(q["required"] for q in pending_questions(control, task["id"])):
                return _vr("Required Worker question remains unanswered", status="blocked", reason_code="awaiting_user")
            workers = worker_results(control, task)
            if not workers or any(i["state"] != "result_ready" for i in workers):
                return _vr(
                    "Some Worker results are missing or unfinished",
                    json.dumps(workers, ensure_ascii=False),
                    status="blocked",
                    reason_code="worker_reports_incomplete",
                )
            proof = {"kind": "worker_reports", "task_revision": task["revision"], "valid": True, "workers": workers}
            latest.update(status="complete", assurance="worker_reports", acceptance=proof, evidence=[])
        return _vr(
            "Worker reports collected from their workspaces",
            json.dumps(workers, ensure_ascii=False),
            ok=True,
            status="passed",
            reason_code="worker_reports_collected",
            state=proof,
        )

    def verify(self, *, messages, tools, cwd, permissions):
        task, session = snapshot().get("task"), current_session()
        if (
            session is not None
            and task
            and self.runtime.get("orchestration", {}).get("enabled")
            and worker_report_only(task)
        ):
            return self._verify_worker_reports(session, task)
        base = dict(messages=messages, tools=tools, cwd=cwd, permissions=permissions)
        mode = self.runtime.get("verificationMode", "always" if self.runtime.get("verifierEnabled") else "auto")
        raw_mut, raw_cnt = getattr(self.project, "turn_mutated_start", 0), getattr(self.project, "turn_start_count", 0)
        turn_mutated_start, turn_start_count = (
            raw_mut if type(raw_mut) is int else 0,
            raw_cnt if type(raw_cnt) is int else 0,
        )
        has_contract = bool(
            task
            and (
                task["criteria"]
                or task.get("required_artifacts")
                or task.get("requirements", {}).get("behavior")
                or self.runtime.get("verificationPreparationCommands")
            )
        )
        plain_answer = bool(task and task["kind"] == "answer" and not has_contract)
        behavior_answer = bool(
            task
            and task["kind"] != "answer"
            and not has_contract
            and mode in {"auto", "adaptive", "off"}
            and tools.mutation_count <= turn_start_count
            and not (
                mode in {"auto", "adaptive"}
                and self.runtime.get("verificationCommands")
                and tools.mutation_count > self.project.start_count
            )
        )
        if (
            plain_answer
            and tools.mutation_count <= turn_start_count
            and (
                (session is not None and _allows_conversational_answer_bypass(session))
                or (
                    mode in {"auto", "adaptive", "off"}
                    and tools.mutation_count > self.project.start_count
                    and not (mode in {"auto", "adaptive"} and self.runtime.get("verificationCommands"))
                )
            )
        ):
            return self._verify(
                **base,
                project_report=_vr(
                    "Conversational answer; no edits or commands in this turn",
                    status="not_run",
                    reason_code="conversation_answer",
                ),
            )
        if behavior_answer:
            return self._verify(
                **base,
                project_report=_vr(
                    "No workspace changes in this turn; treated as answer without running tests",
                    status="not_run",
                    reason_code="no_workspace_changes",
                ),
                behavior_driven_answer=True,
            )
        if (
            task
            and task["kind"] == "answer"
            and task.get("classification", {}).get("read_only_request")
            and (not task["criteria"] or task.get("classification", {}).get("source") == "human_instruction")
        ) or (
            plain_answer
            and (mode == "off" or (mode in {"auto", "adaptive"} and tools.mutation_count <= self.project.start_count))
        ):
            return self._verify(**base)
        turn_paths = list(getattr(tools, "mutated_paths", ())[turn_mutated_start:])
        if (
            task
            and task["kind"] in {"change", "operation"}
            and not has_contract
            and not self.runtime.get("verificationCommands")
            and tools.mutation_count > turn_start_count
            and (
                mode == "off"
                or (
                    mode in {"auto", "adaptive"}
                    and turn_paths
                    and is_docs_only_changes(Path(cwd).resolve(), turn_paths)
                )
            )
        ):
            adaptive = mode in {"auto", "adaptive"}
            return self._verify(
                **base,
                project_report=_vr(
                    "Documentation or asset edit only; project tests not run" if adaptive else "Verification disabled",
                    status="not_run",
                    reason_code="docs_only" if adaptive else "disabled",
                ),
            )
        try:
            acceptance_root, delivered_head, delivered_problem = delivered_acceptance_root(
                session, task, current_scope()
            )
            if delivered_problem is not None:
                return self._verify(
                    **base, project_report=_vr(delivered_problem, reason_code="delivered_version_changed")
                )
            acceptance_cwd = str(acceptance_root) if acceptance_root is not None else cwd
            if preparation := self.runtime.get("verificationPreparationCommands"):
                from pepsicode.core.verification import ProjectVerifier

                prepared = ProjectVerifier(
                    {**self.runtime, "verificationMode": "always", "verificationCommands": preparation},
                    tools,
                    self.project.cancellation_event,
                    hook_engine=self.project.hook_engine,
                ).verify(messages=messages, tools=tools, cwd=acceptance_cwd, permissions=permissions)
                if not prepared.ok:
                    return prepared
            before = workspace_state(acceptance_cwd, include_paths=task_paths(task or {}), reason="acceptance_start")
        except (OSError, ValueError) as error:
            return _vr(str(error), status="blocked", reason_code="verification_snapshot_unavailable")
        run: dict = {
            "acceptance_run_id": uuid.uuid4().hex,
            "task_id": task["id"] if task else None,
            "task_revision": task["revision"] if task else None,
            "criteria_digest": digest(task["criteria"] if task else []),
            "requirements_digest": digest([task.get("required_artifacts", []), task.get("requirements", {})])
            if task
            else digest([]),
            "workspace": summary(before),
            **(
                {"delivered": {"checkout": str(acceptance_root), "head_sha": delivered_head}}
                if acceptance_root is not None
                else {}
            ),
        }
        report = self._verify(**base, acceptance_root=acceptance_root)
        with edit_control() as control:
            latest = control.get("task")
            try:
                changed = (
                    before["digest"]
                    != workspace_state(acceptance_cwd, include_paths=task_paths(task or {}), reason="acceptance_final")[
                        "digest"
                    ]
                )
            except (OSError, ValueError):
                changed = True
            if (
                task
                and latest
                and (
                    (latest["id"], latest["revision"]) != (task["id"], task["revision"])
                    or digest(latest["criteria"]) != run["criteria_digest"]
                    or digest([latest.get("required_artifacts", []), latest.get("requirements", {})])
                    != run["requirements_digest"]
                )
            ):
                changed = True
            if changed:
                if latest:
                    latest.update(status="active", evidence=[], acceptance=None)
                report = _vr(
                    "Verification inputs changed; previous evidence is invalid",
                    "Move generators and fixture setup to verificationPreparationCommands, then verify a stable state.",
                    reason_code="verification_state_changed",
                )
            if latest and task and latest["id"] == task["id"]:
                if report.ok:
                    pending = any(
                        q.get("task_id") == task["id"] and q.get("required", True) and q["status"] == "pending"
                        for q in control.get("questions", [])
                    )
                    scope = current_scope()
                    if (
                        pending
                        or _has_open_todos(control, task["id"])
                        or (
                            scope
                            and (scope.has_unknown or (scope.cancellation_event and scope.cancellation_event.is_set()))
                        )
                    ):
                        latest.update(status="active", evidence=[])
                        report = _vr(
                            "Task prerequisites changed during acceptance",
                            status="blocked",
                            reason_code="acceptance_prerequisite_changed",
                        )
                    else:
                        latest["status"] = "complete"
                latest["acceptance"] = {**run, "valid": report.ok, "reason_code": report.reason_code}
                for item in latest.get("evidence", []):
                    item.update(acceptance_run_id=run["acceptance_run_id"], workspace_digest=before["digest"])
        report.state = run
        latest = snapshot().get("task") or {}
        relevant = {i["path"] for i in latest.get("required_artifacts", [])} | {
            c["path"] for c in latest.get("criteria", []) if "path" in c
        }
        report.progress = (
            digest(
                [
                    run["task_revision"],
                    {p: before["entries"].get(p) for p in sorted(relevant)},
                    sorted(e["criterion_id"] for e in latest.get("evidence", []) if e["status"] == "satisfied"),
                ]
            )
            if task
            else ""
        )
        self.runtime["_lastProjectVerification"] = {
            **self.runtime.get("_lastProjectVerification", {}),
            "state": run,
            **({"ok": False, "status": "failed", "reason_code": report.reason_code} if changed else {}),
        }
        return report

    def _verify(
        self,
        *,
        messages,
        tools,
        cwd,
        permissions,
        project_report=None,
        acceptance_root=None,
        behavior_driven_answer=False,
    ):
        task = snapshot().get("task")
        ref = (task["id"], task["revision"]) if task else None
        if project_report is not None:
            report = project_report
        elif task and task["kind"] == "answer" and task.get("classification", {}).get("read_only_request"):
            report = _vr(
                "Explanation-only request; no project programs executed",
                status="not_run",
                reason_code="explanation_only",
            )
        else:
            report = self.project.verify(messages=messages, tools=tools, cwd=cwd, permissions=permissions)
        self.runtime["_lastProjectVerification"] = asdict(report)
        if not task:
            return report
        if (current := snapshot().get("task")) and _is_stale(current, ref):
            return _vr("New steering invalidated the verification revision", reason_code="stale_task_revision")
        if (scope := current_scope()) and scope.has_unknown:
            return _vr(
                "Reconcile unknown effects before task acceptance", status="blocked", reason_code="unknown_outcome"
            )
        if report.status in {"failed", "blocked", "cancelled"}:
            return report
        state = snapshot()
        if any(q["required"] for q in pending_questions(state, task["id"])):
            return _vr("Required user question remains unanswered", status="blocked", reason_code="awaiting_user")
        is_explicit_answer = task["kind"] == "answer" and (
            (
                task.get("classification", {}).get("read_only_request")
                and task.get("classification", {}).get("source") == "human_instruction"
            )
            or (
                not task["criteria"]
                and not task.get("required_artifacts")
                and not task.get("requirements", {}).get("behavior")
            )
        )
        if (behavior_driven_answer and not _has_open_todos(state, task["id"])) or is_explicit_answer:
            with edit_control() as st:
                latest = st["task"]
                if _is_stale(latest, ref):
                    return _vr("New steering invalidated the answer revision", reason_code="stale_task_revision")
                latest.update(status="answered", acceptance=None, evidence=[])
                if behavior_driven_answer and not is_explicit_answer:
                    latest["assurance"] = "no_workspace_changes"
                elif task.get("classification", {}).get("read_only_request"):
                    latest["assurance"] = "explanation_only"
            return report
        if _has_open_todos(state, task["id"]):
            return _vr(
                "The current task still has unfinished todos",
                "Finish the remaining work and update its todos; acceptance will be checked afterwards.",
                reason_code="pending_todos",
            )
        root_str = str(acceptance_root) if acceptance_root is not None else cwd
        if not task["criteria"]:
            mode = self.runtime.get("verificationMode", "always" if self.runtime.get("verifierEnabled") else "auto")
            if tools.mutation_count > self.project.turn_start_count and (
                (mode in {"auto", "adaptive"} and (report.ok or report.reason_code in {"docs_only", "no_checks"}))
                or (mode == "off" and report.reason_code == "disabled")
            ):
                if missing := _missing_artifact_result(task, root_str, permissions, scope):
                    return missing
                if task.get("requirements", {}).get("behavior"):
                    return _BEHAVIOR_UNVERIFIED
                assurance = (
                    "project_verified"
                    if report.ok
                    else "artifact_checked"
                    if report.reason_code == "docs_only"
                    else "unverified_edit"
                )
                with edit_control() as control:
                    latest = control["task"]
                    if _is_stale(latest, ref):
                        return _vr(
                            "Task changed during verification; admit the new instruction and recheck",
                            reason_code="stale_task_revision",
                        )
                    latest.update(status="complete", assurance=assurance, evidence=[])
                reason = (
                    report.reason
                    if report.ok
                    else "Documentation/asset changes completed without project tests"
                    if report.reason_code == "docs_only"
                    else "Changes completed; no project checks configured or enabled"
                )
                return _vr(
                    reason,
                    report.details,
                    ok=True,
                    status="passed",
                    reason_code=report.reason_code or "adaptive_complete",
                )
            return _vr(
                "The requested task has no acceptance conditions yet",
                "Call task_state with the current task id/revision and define concrete conditions tied to the user's objective; a plan or unrelated green tests are insufficient.",
                reason_code="task_incomplete",
            )
        if missing := _missing_artifact_result(task, root_str, permissions, scope):
            return missing
        if task.get("criteria_revision") != task["revision"]:
            return _vr(
                "Review acceptance against the new user instructions",
                "Inspect task_state and define the conditions for this exact revision; earlier evidence cannot accept changed requirements.",
                reason_code="stale_acceptance",
            )
        if task.get("requirements", {}).get("behavior") and not any(c["kind"] == "command" for c in task["criteria"]):
            return _BEHAVIOR_UNVERIFIED
        from pepsicode.core.verification import execution_argv

        evidence, roots = [], {}
        for criterion in task["criteria"]:
            c_cwd = cwd if criterion["kind"] == "file_unchanged" or acceptance_root is None else str(acceptance_root)
            roots[criterion["id"]] = c_cwd
            ctx = ToolContext(
                c_cwd,
                permissions=permissions,
                execution=scope,
                cancellation_event=self.project.cancellation_event,
                for_verification=True,
            )
            evidence.append(
                evaluate_criterion(
                    criterion,
                    task,
                    ctx,
                    tools,
                    hook_engine=None if criterion["kind"].startswith("file_") else self.project.hook_engine,
                    files=FILES,
                    fallback_tool=run_command_tool,
                    argv_builder=execution_argv,
                )
            )
        recheck_file_versions(evidence, roots, permissions=permissions, scope=scope, files=FILES)
        has_cmd = any(c["kind"] == "command" for c in task["criteria"])
        with edit_control() as control:
            latest = control["task"]
            if _is_stale(latest, ref):
                latest["evidence"] = []
                return _vr(
                    "Task changed during verification; admit the new instruction and recheck",
                    reason_code="stale_task_revision",
                )
            latest["evidence"] = evidence
            passed = all(i["status"] == "satisfied" for i in evidence)
            latest.update(status="active", assurance="behavior_checked" if has_cmd else "artifact_checked")
        if not passed:
            return _vr(
                "Task acceptance conditions are not satisfied",
                json.dumps(evidence, ensure_ascii=False),
                reason_code="task_incomplete",
            )
        return _vr(
            "Targeted behavior checks passed; coverage is limited to the declared checks"
            if has_cmd
            else "Artifacts checked; behavior has not been verified",
            json.dumps({"acceptance": evidence, "project": asdict(report)}, ensure_ascii=False),
            ok=True,
            status="passed",
            reason_code="task_acceptance",
        )


def settle_task(messages, runtime, stop_reason):
    scope = current_scope()
    with edit_control() as control:
        if not (task := control.get("task")):
            return
        last = messages[-1] if messages else {}
        if scope and scope.has_unknown:
            task["status"] = "unknown"
        elif scope and scope.cancellation_event and scope.cancellation_event.is_set():
            task["status"] = "cancelled"
        elif last.get("awaitingUser"):
            task["status"] = "waiting_user"
        elif last.get("isError"):
            task["status"] = "incomplete"
        elif task["status"] not in {"complete", "answered"}:
            task["status"] = "blocked" if stop_reason == "blocked" else "incomplete"
        st = task["status"]
        task["recovery"] = {
            "reason_code": last.get("finishReason")
            or (runtime.get("_lastVerification") or {}).get("reason_code")
            or stop_reason,
            "next_action": (
                "observe_and_reconcile"
                if st == "unknown"
                else "answer_question"
                if st == "waiting_user"
                else "resume_and_recheck"
                if st not in {"complete", "answered"}
                else "none"
            ),
        }
        runtime["_lastTask"] = json.loads(json.dumps(task))
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                msg["task"] = runtime["_lastTask"]
                break
