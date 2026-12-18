"""Task acceptance is separate from project regression checks and normal turn exit."""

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


def settle_task_failure(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BaseException as error:
            permissions = kwargs.get("permissions")
            if permissions and hasattr(permissions, "clear_task_grants"):
                permissions.clear_task_grants()
            from pepsicode.cancellation import TurnCancelledError
            from pepsicode.execution.runtime import ModelRequestLimitError
            from pepsicode.llm.cost_tracker import BudgetExceededError

            with edit_control() as control:
                task = control.get("task")
                if task:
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
        self.project = project
        self.runtime = runtime

    def _verify_worker_reports(self, session, task):
        with edit_control(session=session) as control:
            latest = control["task"]
            if (latest["id"], latest["revision"]) != (task["id"], task["revision"]) or latest.get(
                "admitted_revision"
            ) != latest["revision"]:
                return VerificationResult(False, "Task changed before Worker reports were collected", status="blocked")
            scope = current_scope()
            if scope and scope.has_unknown:
                return VerificationResult(False, "Reconcile unknown effects before reporting", status="blocked")
            if any(q["required"] for q in pending_questions(control, task["id"])):
                return VerificationResult(
                    False, "Required Worker question remains unanswered", status="blocked", reason_code="awaiting_user"
                )
            workers = worker_results(control, task)
            if not workers or any(item["state"] != "result_ready" for item in workers):
                return VerificationResult(
                    False,
                    "Some Worker results are missing or unfinished",
                    json.dumps(workers, ensure_ascii=False),
                    status="blocked",
                    reason_code="worker_reports_incomplete",
                )
            proof = {
                "kind": "worker_reports",
                "task_revision": task["revision"],
                "valid": True,
                "workers": workers,
            }
            latest.update(status="complete", assurance="worker_reports", acceptance=proof, evidence=[])
        return VerificationResult(
            True,
            "Worker reports collected from their workspaces",
            json.dumps(workers, ensure_ascii=False),
            status="passed",
            reason_code="worker_reports_collected",
            state=proof,
        )

    def verify(self, *, messages, tools, cwd, permissions):
        task = snapshot().get("task")
        session = current_session()
        if (
            session is not None
            and task
            and self.runtime.get("orchestration", {}).get("enabled")
            and worker_report_only(task)
        ):
            return self._verify_worker_reports(session, task)
        mode = self.runtime.get("verificationMode", "always" if self.runtime.get("verifierEnabled") else "auto")
        turn_mutated_start = getattr(self.project, "turn_mutated_start", 0)
        if not isinstance(turn_mutated_start, int) or isinstance(turn_mutated_start, bool):
            turn_mutated_start = 0
        turn_start_count = getattr(self.project, "turn_start_count", 0)
        if not isinstance(turn_start_count, int) or isinstance(turn_start_count, bool):
            turn_start_count = 0
        has_explicit_contract = bool(
            task
            and (
                task["criteria"]
                or task.get("required_artifacts")
                or task.get("requirements", {}).get("behavior")
                or self.runtime.get("verificationPreparationCommands")
            )
        )
        plain_answer = bool(task and task["kind"] == "answer" and not has_explicit_contract)
        behavior_driven_answer = bool(
            task
            and task["kind"] != "answer"
            and not has_explicit_contract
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
            # Everyday chat / Q&A makes no claim about project behavior. Prior
            # unverified work remains pending for the next coding task; it must
            # not force repository snapshots or full tests after a chat reply.
            return self._verify(
                messages=messages,
                tools=tools,
                cwd=cwd,
                permissions=permissions,
                project_report=VerificationResult(
                    False,
                    "Conversational answer; no edits or commands in this turn",
                    status="not_run",
                    reason_code="conversation_answer",
                ),
            )
        if behavior_driven_answer:
            # Behavior-driven boundary: when no workspace mutations occurred in
            # this turn and no explicit artifact/acceptance contract exists,
            # treat the turn as a conversational answer rather than rejecting on
            # keyword-inferred task kind.
            return self._verify(
                messages=messages,
                tools=tools,
                cwd=cwd,
                permissions=permissions,
                project_report=VerificationResult(
                    False,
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
            # An explanation makes no workspace-behavior claim. Do not scan a
            # large or partially unreadable repository merely to answer it.
            return self._verify(messages=messages, tools=tools, cwd=cwd, permissions=permissions)
        turn_paths = list(getattr(tools, "mutated_paths", ())[turn_mutated_start:])
        lightweight_edit = bool(
            task
            and task["kind"] in {"change", "operation"}
            and not has_explicit_contract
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
        )
        if lightweight_edit:
            light_report = VerificationResult(
                False,
                "Documentation or asset edit only; project tests not run"
                if mode in {"auto", "adaptive"}
                else "Verification disabled",
                status="not_run",
                reason_code="docs_only" if mode in {"auto", "adaptive"} else "disabled",
            )
            return self._verify(
                messages=messages,
                tools=tools,
                cwd=cwd,
                permissions=permissions,
                project_report=light_report,
            )
        try:
            acceptance_root, delivered_head, delivered_problem = delivered_acceptance_root(
                session, task, current_scope()
            )
            if delivered_problem is not None:
                return self._verify(
                    messages=messages,
                    tools=tools,
                    cwd=cwd,
                    permissions=permissions,
                    project_report=VerificationResult(
                        False, delivered_problem, status="failed", reason_code="delivered_version_changed"
                    ),
                )
            acceptance_cwd = str(acceptance_root) if acceptance_root is not None else cwd
            preparation = self.runtime.get("verificationPreparationCommands")
            if preparation:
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
            return VerificationResult(
                False, str(error), status="blocked", reason_code="verification_snapshot_unavailable"
            )
        run = {
            "acceptance_run_id": uuid.uuid4().hex,
            "task_id": task["id"] if task else None,
            "task_revision": task["revision"] if task else None,
            "criteria_digest": digest(task["criteria"] if task else []),
            "requirements_digest": digest([task.get("required_artifacts", []), task.get("requirements", {})])
            if task
            else digest([]),
            "workspace": summary(before),
        }
        if acceptance_root is not None:
            run["delivered"] = {"checkout": str(acceptance_root), "head_sha": delivered_head}
        report = self._verify(
            messages=messages, tools=tools, cwd=cwd, permissions=permissions, acceptance_root=acceptance_root
        )
        with edit_control() as control:
            latest = control.get("task")
            try:
                after = workspace_state(acceptance_cwd, include_paths=task_paths(task or {}), reason="acceptance_final")
                changed = before["digest"] != after["digest"]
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
                report = VerificationResult(
                    False,
                    "Verification inputs changed; previous evidence is invalid",
                    "Move generators and fixture setup to verificationPreparationCommands, then verify a stable state.",
                    status="failed",
                    reason_code="verification_state_changed",
                )
            if latest and task and latest["id"] == task["id"]:
                if report.ok:
                    pending = any(
                        q.get("task_id") == task["id"] and q.get("required", True) and q["status"] == "pending"
                        for q in control.get("questions", [])
                    )
                    todos = any(
                        t.get("task_id") == task["id"] and t.get("required", True) and t["status"] != "completed"
                        for t in control.get("todos", [])
                    )
                    scope = current_scope()
                    if (
                        pending
                        or todos
                        or (
                            scope
                            and (scope.has_unknown or (scope.cancellation_event and scope.cancellation_event.is_set()))
                        )
                    ):
                        latest.update(status="active", evidence=[])
                        report = VerificationResult(
                            False,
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
        # Only requested artifacts and satisfied behavior checks count as
        # progress. Logs, Todo wording and unrelated file churn do not.
        latest = snapshot().get("task") or {}
        relevant = {item["path"] for item in latest.get("required_artifacts", [])}
        relevant.update(c["path"] for c in latest.get("criteria", []) if "path" in c)
        report.progress = digest(
            [
                run["task_revision"],
                {p: before["entries"].get(p) for p in sorted(relevant)},
                sorted(e["criterion_id"] for e in latest.get("evidence", []) if e["status"] == "satisfied"),
            ]
        )
        if not task:
            report.progress = ""  # Legacy verifier-only callers have no task relevance map.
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
            report = VerificationResult(
                False,
                "Explanation-only request; no project programs executed",
                status="not_run",
                reason_code="explanation_only",
            )
        else:
            report = self.project.verify(messages=messages, tools=tools, cwd=cwd, permissions=permissions)
        self.runtime["_lastProjectVerification"] = asdict(report)
        if not task:
            return report
        current = snapshot().get("task")
        if current and (
            (current["id"], current["revision"]) != ref or current.get("admitted_revision") != current["revision"]
        ):
            return VerificationResult(
                False,
                "New steering invalidated the verification revision",
                status="failed",
                reason_code="stale_task_revision",
            )
        scope = current_scope()
        if scope and scope.has_unknown:
            return VerificationResult(
                False,
                "Reconcile unknown effects before task acceptance",
                status="blocked",
                reason_code="unknown_outcome",
            )
        if report.status in {"failed", "blocked", "cancelled"}:
            return report
        state = snapshot()
        if any(q["required"] for q in pending_questions(state, task["id"])):
            return VerificationResult(
                False, "Required user question remains unanswered", status="blocked", reason_code="awaiting_user"
            )
        if behavior_driven_answer and not any(
            item.get("task_id") == task["id"] and item.get("required", True) and item["status"] != "completed"
            for item in state.get("todos", [])
        ):
            with edit_control() as state:
                latest = state["task"]
                if (latest["id"], latest["revision"]) != ref or latest.get("admitted_revision") != latest["revision"]:
                    return VerificationResult(
                        False,
                        "New steering invalidated the answer revision",
                        status="failed",
                        reason_code="stale_task_revision",
                    )
                latest["status"] = "answered"
                latest["acceptance"] = None
                latest["evidence"] = []
                latest["assurance"] = "no_workspace_changes"
            return report
        if task["kind"] == "answer" and (
            (
                task.get("classification", {}).get("read_only_request")
                and task.get("classification", {}).get("source") == "human_instruction"
            )
            or (
                not task["criteria"]
                and not task.get("required_artifacts")
                and not task.get("requirements", {}).get("behavior")
            )
        ):
            with edit_control() as state:
                latest = state["task"]
                if (latest["id"], latest["revision"]) != ref or latest.get("admitted_revision") != latest["revision"]:
                    return VerificationResult(
                        False,
                        "New steering invalidated the answer revision",
                        status="failed",
                        reason_code="stale_task_revision",
                    )
                state["task"]["status"] = "answered"
                state["task"]["acceptance"] = None
                state["task"]["evidence"] = []
                if task.get("classification", {}).get("read_only_request"):
                    state["task"]["assurance"] = "explanation_only"
            return report
        if any(
            item.get("task_id") == task["id"] and item.get("required", True) and item["status"] != "completed"
            for item in state.get("todos", [])
        ):
            return VerificationResult(
                False,
                "The current task still has unfinished todos",
                "Finish the remaining work and update its todos; acceptance will be checked afterwards.",
                status="failed",
                reason_code="pending_todos",
            )
        if not task["criteria"]:
            mode = self.runtime.get("verificationMode", "always" if self.runtime.get("verifierEnabled") else "auto")
            adaptive_candidate = tools.mutation_count > self.project.turn_start_count and (
                (mode in {"auto", "adaptive"} and (report.ok or report.reason_code in {"docs_only", "no_checks"}))
                or (mode == "off" and report.reason_code == "disabled")
            )
            if adaptive_candidate:
                for artifact in task.get("required_artifacts", []):
                    path = artifact["path"]
                    context = ToolContext(
                        str(acceptance_root) if acceptance_root is not None else cwd,
                        permissions=permissions,
                        execution=scope,
                    )
                    if FILES.snapshot(context, path, observe=False).content is None:
                        return VerificationResult(
                            False,
                            f"Required artifact is absent: {path}",
                            "Create and inspect the requested artifact; unrelated existing files cannot substitute.",
                            status="failed",
                            reason_code="missing_required_artifact",
                        )
                if task.get("requirements", {}).get("behavior"):
                    return VerificationResult(
                        False,
                        "Behavior still lacks a targeted check",
                        "Add a behavior command; static artifacts cannot prove this structured requirement.",
                        status="failed",
                        reason_code="behavior_unverified",
                    )
                assurance = (
                    "project_verified"
                    if report.ok
                    else "artifact_checked"
                    if report.reason_code == "docs_only"
                    else "unverified_edit"
                )
                with edit_control() as control:
                    latest = control["task"]
                    if (latest["id"], latest["revision"]) != ref or latest.get("admitted_revision") != latest[
                        "revision"
                    ]:
                        return VerificationResult(
                            False,
                            "Task changed during verification; admit the new instruction and recheck",
                            status="failed",
                            reason_code="stale_task_revision",
                        )
                    latest["status"] = "complete"
                    latest["assurance"] = assurance
                    latest["evidence"] = []
                reason = (
                    report.reason
                    if report.ok
                    else "Documentation/asset changes completed without project tests"
                    if report.reason_code == "docs_only"
                    else "Changes completed; no project checks configured or enabled"
                )
                return VerificationResult(
                    True,
                    reason,
                    report.details,
                    status="passed",
                    reason_code=report.reason_code or "adaptive_complete",
                )
            return VerificationResult(
                False,
                "The requested task has no acceptance conditions yet",
                "Call task_state with the current task id/revision and define concrete conditions tied to the user's objective; a plan or unrelated green tests are insufficient.",
                status="failed",
                reason_code="task_incomplete",
            )
        for artifact in task.get("required_artifacts", []):
            path = artifact["path"]
            context = ToolContext(
                str(acceptance_root) if acceptance_root is not None else cwd, permissions=permissions, execution=scope
            )
            if FILES.snapshot(context, path, observe=False).content is None:
                return VerificationResult(
                    False,
                    f"Required artifact is absent: {path}",
                    "Create and inspect the requested artifact; unrelated existing files cannot substitute.",
                    status="failed",
                    reason_code="missing_required_artifact",
                )
        if task.get("criteria_revision") != task["revision"]:
            return VerificationResult(
                False,
                "Review acceptance against the new user instructions",
                "Inspect task_state and define the conditions for this exact revision; earlier evidence cannot accept changed requirements.",
                status="failed",
                reason_code="stale_acceptance",
            )
        if task.get("requirements", {}).get("behavior") and not any(c["kind"] == "command" for c in task["criteria"]):
            return VerificationResult(
                False,
                "Behavior still lacks a targeted check",
                "Add a behavior command; static artifacts cannot prove this structured requirement.",
                status="failed",
                reason_code="behavior_unverified",
            )
        from pepsicode.core.verification import execution_argv

        evidence = []
        roots = {}
        for criterion in task["criteria"]:
            # The delivered version carries the artifact and behavior claims.
            # ``file_unchanged`` protects the user's own workspace and keeps
            # its baseline comparison at the orchestrator's working directory.
            if criterion["kind"] == "file_unchanged" or acceptance_root is None:
                criterion_cwd = cwd
            else:
                criterion_cwd = str(acceptance_root)
            roots[criterion["id"]] = criterion_cwd
            context = ToolContext(
                criterion_cwd,
                permissions=permissions,
                execution=scope,
                cancellation_event=self.project.cancellation_event,
                for_verification=True,
            )
            evidence.append(
                evaluate_criterion(
                    criterion,
                    task,
                    context,
                    tools,
                    hook_engine=self.project.hook_engine if not criterion["kind"].startswith("file_") else None,
                    files=FILES,
                    fallback_tool=run_command_tool,
                    argv_builder=execution_argv,
                )
            )
        recheck_file_versions(evidence, roots, permissions=permissions, scope=scope, files=FILES)
        with edit_control() as control:
            latest = control["task"]
            stale = (latest["id"], latest["revision"]) != ref or latest.get("admitted_revision") != latest["revision"]
            if stale:
                latest["evidence"] = []
                return VerificationResult(
                    False,
                    "Task changed during verification; admit the new instruction and recheck",
                    status="failed",
                    reason_code="stale_task_revision",
                )
            latest["evidence"] = evidence
            passed = all(item["status"] == "satisfied" for item in evidence)
            latest["status"] = "active"
            latest["assurance"] = (
                "behavior_checked" if any(c["kind"] == "command" for c in task["criteria"]) else "artifact_checked"
            )
        if not passed:
            return VerificationResult(
                False,
                "Task acceptance conditions are not satisfied",
                json.dumps(evidence, ensure_ascii=False),
                status="failed",
                reason_code="task_incomplete",
            )
        return VerificationResult(
            True,
            "Targeted behavior checks passed; coverage is limited to the declared checks"
            if any(c["kind"] == "command" for c in task["criteria"])
            else "Artifacts checked; behavior has not been verified",
            json.dumps({"acceptance": evidence, "project": asdict(report)}, ensure_ascii=False),
            status="passed",
            reason_code="task_acceptance",
        )


def settle_task(messages, runtime, stop_reason):
    scope = current_scope()
    with edit_control() as control:
        task = control.get("task")
        if not task:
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
        task["recovery"] = {
            "reason_code": last.get("finishReason")
            or (runtime.get("_lastVerification") or {}).get("reason_code")
            or stop_reason,
            "next_action": "observe_and_reconcile"
            if task["status"] == "unknown"
            else "answer_question"
            if task["status"] == "waiting_user"
            else "resume_and_recheck"
            if task["status"] not in {"complete", "answered"}
            else "none",
        }
        runtime["_lastTask"] = json.loads(json.dumps(task))
        for message in reversed(messages):
            if message.get("role") == "assistant":
                message["task"] = runtime["_lastTask"]
                break
