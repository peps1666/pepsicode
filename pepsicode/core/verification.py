"""Shared verified execution for terminal, piped CLI and desktop turns."""

from __future__ import annotations

import os
import threading
from dataclasses import asdict
from pathlib import Path

from pepsicode.core.acceptance_runner import execution_argv as execution_argv
from pepsicode.core.acceptance_runner import run_verification_command
from pepsicode.core.agent_loop import append_queued_inputs
from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.loop_engine import VerificationResult, run_loop
from pepsicode.core.session_tree import checkpoint_messages, current_session
from pepsicode.core.task_control import begin_task, edit_control, is_continuation, pending_questions, snapshot
from pepsicode.core.task_verification import TaskVerifier, settle_task, settle_task_failure
from pepsicode.core.verification_discovery import Check as Check
from pepsicode.core.verification_discovery import (
    command_timeout,
    discover_checks,
    filter_checks_for_paths,
    is_docs_only_changes,
)
from pepsicode.execution.runtime import scoped_turn
from pepsicode.tooling import ToolContext
from pepsicode.tools.run_command import run_command_tool
from pepsicode.workspace import resolve_tool_path


def snapshot_verification_state(tools, runtime=None) -> dict:
    return {
        "version": 1,
        "pending": getattr(tools, "mutation_count", 0) > getattr(tools, "verified_mutation_count", 0),
        "last_report": (runtime or {}).get("_lastVerification"),
    }


def restore_verification_state(tools, runtime, state, messages=()) -> None:
    if isinstance(state, dict) and isinstance(state.get("pending"), bool):
        pending = state["pending"]
    else:

        def could_modify(msg):
            if msg.get("role") != "assistant_tool_call":
                return False
            if (tool := tools.find(msg.get("toolName", ""))) is None:
                return True
            try:
                return tool.modifies_workspace(tool.validator(msg.get("input", {})))
            except Exception:  # noqa: BLE001
                return True

        pending = any(could_modify(m) for m in messages)
    tools.mutation_count, tools.verified_mutation_count = int(pending), 0
    if runtime is not None:
        runtime.pop("_lastVerification", None)
        if isinstance(state, dict) and isinstance(state.get("last_report"), dict):
            runtime["_lastVerification"] = state["last_report"]


class ProjectVerifier:
    def __init__(
        self, runtime: dict, tools, cancellation_event=None, on_tool_start=None, on_tool_result=None, hook_engine=None
    ) -> None:
        self.runtime = runtime
        self.start_count = getattr(tools, "verified_mutation_count", 0)
        self.turn_start_count = getattr(tools, "mutation_count", 0)
        self.turn_mutated_start = len(getattr(tools, "mutated_paths", ()))
        self.cancellation_event = cancellation_event if cancellation_event is not None else threading.Event()
        self.on_tool_start, self.on_tool_result, self.hook_engine = on_tool_start, on_tool_result, hook_engine

    def verify(self, *, messages, tools, cwd, permissions) -> VerificationResult:
        mode = self.runtime.get("verificationMode", "always" if self.runtime.get("verifierEnabled") else "auto")
        if mode not in {"auto", "adaptive", "always", "off"}:
            return VerificationResult(
                False, "Invalid verificationMode; choose auto, adaptive, always or off", status="blocked"
            )
        if mode == "off":
            return VerificationResult(False, "Verification disabled", status="not_run", reason_code="disabled")
        if mode in {"auto", "adaptive"} and getattr(tools, "mutation_count", 0) <= self.start_count:
            return VerificationResult(
                False,
                "No edits or commands in this turn; verification not run",
                status="not_run",
                reason_code="no_changes",
            )
        if permissions is not None and (permissions.is_plan_mode or permissions.access_mode.value == "read_only"):
            return VerificationResult(
                False, "Read-only/Plan mode; verification commands not run", status="not_run", reason_code="read_only"
            )
        turn_paths = list(getattr(tools, "mutated_paths", ())[self.turn_mutated_start :])
        adaptive = mode in {"auto", "adaptive"} and self.runtime.get("verificationCommands") is None
        if (
            adaptive
            and getattr(tools, "mutation_count", 0) > self.turn_start_count
            and turn_paths
            and is_docs_only_changes(Path(cwd).resolve(), turn_paths)
        ):
            return VerificationResult(
                False,
                "Documentation or asset edit only; project tests not run",
                status="not_run",
                reason_code="docs_only",
            )
        try:
            checks = discover_checks(
                cwd, self.runtime.get("verificationCommands"), self.runtime.get("verificationDiscovery")
            )
            if adaptive and turn_paths:
                checks = filter_checks_for_paths(checks, Path(cwd).resolve(), turn_paths)
            timeout = command_timeout(self.runtime.get("verificationTimeout", 120))
        except (ValueError, OSError, TypeError) as error:
            return VerificationResult(False, str(error), status="blocked")
        if not checks:
            return VerificationResult(
                False, "No verification commands found; result is unverified", status="not_run", reason_code="no_checks"
            )
        reports, failed, not_run = [], [], []
        for check in checks:
            if self.cancellation_event is not None and self.cancellation_event.is_set():
                return VerificationResult(False, "Verification stopped by user", status="cancelled")
            ctx = ToolContext(
                cwd=cwd,
                permissions=permissions,
                cancellation_event=self.cancellation_event,
                hooks=self.hook_engine,
                command_is_argv=True,
                for_verification=True,
            )
            try:
                target, argv = (
                    resolve_tool_path(ctx, check.cwd, "command_cwd"),
                    execution_argv(check.argv, windows=os.name == "nt"),
                )
                data = {"command": argv[0], "args": argv[1:], "cwd": str(target), "timeout": check.timeout or timeout}
                if self.on_tool_start:
                    self.on_tool_start("verification", {"name": check.name, **data})
                result = run_verification_command(
                    tools, data, ctx, cache_prefix="pepsi-verify-cache-", fallback_tool=run_command_tool, env=check.env
                )
                if self.on_tool_result:
                    self.on_tool_result("verification", f"{check.name}\n{result.output}", not result.ok)
            except (ValueError, OSError, PermissionError) as error:
                return VerificationResult(False, f"Verification could not run: {check.name}", str(error), "blocked")
            if self.cancellation_event is not None and self.cancellation_event.is_set():
                return VerificationResult(False, "Verification stopped by user", result.output, "cancelled")
            outcome = (
                "not_run" if result.exit_code in check.no_tests_exit_codes else "passed" if result.ok else "failed"
            )
            reports.append(f"{check.name}: {outcome}\n{result.output[:8000]}")
            if result.status in {"blocked", "cancelled", "error"}:
                return VerificationResult(
                    False,
                    f"Verification could not run: {check.name}",
                    "\n".join(reports),
                    "cancelled" if result.status == "cancelled" else "blocked",
                )
            (not_run if outcome == "not_run" else failed).append(check.name) if outcome != "passed" else None
        if failed:
            return VerificationResult(
                False, f"{len(failed)} verification check(s) failed: {', '.join(failed)}", "\n".join(reports), "failed"
            )
        if not_run:
            return VerificationResult(
                False,
                f"No tests collected: {', '.join(not_run)}",
                "\n".join(reports),
                "not_run",
                reason_code="no_tests",
            )
        tools.verified_mutation_count = getattr(tools, "mutation_count", 0)
        return VerificationResult(True, f"{len(checks)} verification check(s) passed", "\n".join(reports), "passed")


def run_verified_turn(*, runtime, runner, **options):
    session, perms = current_session(), options.get("permissions")
    if (
        session is None
        or not (runtime or {}).get("orchestration", {}).get("enabled")
        or perms is None
        or perms.is_plan_mode
        or perms.mode == "read_only"
    ):
        return _run_verified_turn(runtime=runtime, runner=runner, **options)
    from pepsicode.orchestration.interactive import coordinator_runner
    from pepsicode.orchestration.runtime import own_session, own_workspace

    hooks = options.get("hook_engine")
    with own_session(session.session_id), own_workspace(session.workspace):
        try:
            work = (session.task_control.get("orchestration") or {}).get("effects", [])
            if any(e["state"] in {"claimed", "recovery_pending"} for e in work):
                msgs = options["messages"]
                human = next(
                    (m["content"] for m in reversed(msgs) if m["role"] == "user" and not m.get("internal")), ""
                )
                if not is_continuation(human):
                    res = [
                        *msgs,
                        {
                            "role": "assistant",
                            "content": "A Worker was interrupted. Send “继续” to recover the current task first.",
                            "isError": True,
                            "finishReason": "orchestration_recovery",
                        },
                    ]
                    checkpoint_messages(res)
                    if inbox := options.get("input_queue"):
                        inbox.close()
                    return res
            return _run_verified_turn(runtime=runtime, runner=coordinator_runner(session, runtime, runner), **options)
        finally:
            if hooks:
                hooks.wait_background()


@scoped_turn
def _run_verified_turn(
    *,
    runtime: dict | None,
    runner,
    input_queue: TurnInputQueue | None = None,
    on_verification=None,
    task_kind=None,
    acceptance=None,
    task_requirements=None,
    **options,
):
    runtime = runtime if runtime is not None else {}
    if input_queue is None:
        return _run_verified_turn_once(
            runtime=runtime,
            runner=runner,
            on_verification=on_verification,
            task_kind=task_kind,
            acceptance=acceptance,
            task_requirements=task_requirements,
            **options,
        )
    try:
        while True:
            messages = _run_verified_turn_once(
                runtime=runtime,
                runner=runner,
                on_verification=on_verification,
                input_queue=input_queue,
                task_kind=task_kind,
                acceptance=acceptance,
                task_requirements=task_requirements,
                **options,
            )
            ev, rep = options.get("cancellation_event"), runtime.get("_lastVerification") or {}
            if (
                (ev is not None and ev.is_set())
                or (messages and (messages[-1].get("isError") or messages[-1].get("awaitingUser")))
                or rep.get("status") in {"failed", "blocked", "cancelled"}
            ):
                return messages
            if not (pending := input_queue.next_or_close()):
                return messages
            append_queued_inputs(
                messages,
                pending,
                cwd=options["cwd"],
                permissions=options.get("permissions"),
                hook_engine=options.get("hook_engine"),
                agent_scope=options.get("agent_scope", "main"),
            )
            options["messages"], task_kind, acceptance, task_requirements = messages, None, None, None
    finally:
        input_queue.close()


@settle_task_failure
def _run_verified_turn_once(
    *,
    runtime: dict | None,
    runner,
    on_verification=None,
    task_kind=None,
    acceptance=None,
    task_requirements=None,
    **options,
):
    runtime = runtime if runtime is not None else {}
    task = begin_task(
        options.get("messages", []), {**runtime, **({"taskKind": task_kind} if task_kind is not None else {})}
    )
    if task:
        from pepsicode.core.task_acceptance import validate_criteria, validate_requirements
        from pepsicode.execution.filesystem import FILES

        inputs = runtime.get("verificationInputs", [])
        if inputs:
            validate_criteria(
                [{"id": str(i), "kind": "file_exists", "path": p} for i, p in enumerate(inputs)], cwd=options["cwd"]
            )
        reqs = validate_requirements(task_requirements, cwd=options["cwd"]) if task_requirements is not None else None
        cfg = acceptance if acceptance is not None else runtime.get("taskAcceptance")
        val_cfg = validate_criteria(cfg, cwd=options["cwd"]) if cfg is not None else None
        cand_paths = {i["path"] for i in task.get("file_mentions", [])} | {
            c["path"] for c in (val_cfg if val_cfg is not None else task["criteria"]) if c["kind"] == "file_unchanged"
        }
        missing_base = [p for p in cand_paths if p not in task.get("file_baselines", {})]
        baselines = {
            p: FILES.snapshot(
                ToolContext(options["cwd"], permissions=options.get("permissions")), p, observe=False
            ).version
            for p in missing_base
        }
        if inputs or task.get("verification_inputs") != inputs or reqs is not None or val_cfg is not None or baselines:
            with edit_control() as control:
                cur = control["task"]
                cur["verification_inputs"] = inputs
                if reqs is not None:
                    cur["requirements"] = reqs
                    cur["required_artifacts"] = [
                        {"path": p, "source": reqs["source"]} for p in reqs.get("artifacts", [])
                    ]
                    if reqs["artifacts"] and not cur["criteria"]:
                        cur["criteria"] = [
                            {"id": f"required-{i}", "kind": "file_exists", "path": p}
                            for i, p in enumerate(reqs["artifacts"])
                        ]
                        cur["criteria_revision"] = cur["revision"]
                    for cond in cur["criteria"]:
                        if cond.get("path") in reqs["artifacts"]:
                            cur.setdefault("criterion_sources", {})[cond["id"]] = {
                                "source": reqs["source"],
                                "input_id": task["inputs"][-1],
                                "purpose": "Verify an explicitly required artifact",
                            }
                    if reqs["behavior"] or reqs["artifacts"]:
                        cur["classification"] = {"source": "caller", "locked": True, "kind": "change"}
                        if cur["kind"] == "answer":
                            cur["kind"] = "change"
                if val_cfg is not None:
                    cur["criteria"], cur["criteria_revision"] = val_cfg, cur["revision"]
                    cur["criterion_sources"] = {
                        c["id"]: {"source": "caller", "input_id": task["inputs"][-1]} for c in cur["criteria"]
                    }
                if baselines:
                    cur.setdefault("file_baselines", {}).update(baselines)
    runtime.pop("_lastVerification", None)
    event, report, progress = options.get("cancellation_event"), None, options.get("on_progress_message")

    def verified(result, announce=True):
        nonlocal report
        report = {**asdict(result), "status": result.status or ("passed" if result.ok else "failed")}
        runtime["_lastVerification"] = report
        if on_verification:
            on_verification(report)
        if announce and progress and not on_verification and report["status"] != "not_run":
            progress(f"Verification [{report['status']}]: {result.reason}")

    verifier = ProjectVerifier(
        runtime,
        options["tools"],
        event,
        options.get("on_tool_start"),
        options.get("on_tool_result"),
        options.get("hook_engine"),
    )
    common_keys = {"model", "tools", "messages", "cwd", "permissions", "context_manager", "cost_tracker", "memory"}
    result = run_loop(
        **{k: options[k] for k in common_keys if k in options},
        runner=runner,
        turn_options={
            k: v for k, v in options.items() if k not in common_keys | {"cancellation_event", "cost_limit_usd"}
        },
        cancellation_event=event,
        verifier=TaskVerifier(verifier, runtime),
        max_iterations=runtime.get("maxIterations", 3),
        no_progress_limit=runtime.get("verificationNoProgressLimit", 2),
        cost_limit_usd=options.get("cost_limit_usd", runtime.get("budgetLimitUsd")),
        on_verify=verified,
        model_recovery_limit=runtime.get("modelRecoveryLimit", 1),
    )
    if report is None:
        cancelled = result.stop_reason == "cancelled"
        verified(
            VerificationResult(
                False,
                "Verification stopped by user" if cancelled else "Agent turn failed before verification",
                status="cancelled" if cancelled else "not_run",
            ),
            announce=False,
        )
    if result.stop_reason in {"no_progress", "max_iterations"}:
        msg = f"Verification failed; stopped after {result.iterations} iteration(s) ({result.stop_reason}). {report['reason'] if report else ''}"
        result.messages.append({"role": "assistant", "content": msg, "isError": True})
        if cb := (options.get("on_error_message") or options.get("on_assistant_message")):
            cb(msg)
    if (
        report
        and report.get("reason_code") == "awaiting_user"
        and not (result.messages and result.messages[-1].get("awaitingUser"))
    ):
        ctrl = snapshot()
        pending = [q["question"] for q in pending_questions(ctrl, (ctrl.get("task") or {}).get("id")) if q["required"]]
        result.messages.append(
            {"role": "assistant", "content": "\n".join(pending) or "Waiting for your reply.", "awaitingUser": True}
        )
    checkpoint_messages(result.messages)
    settle_task(result.messages, runtime, result.stop_reason)
    if (perms := options.get("permissions")) and hasattr(perms, "clear_task_grants"):
        perms.clear_task_grants()
    if report is not None:
        for item in reversed(result.messages):
            if item.get("role") == "assistant":
                item["verification"] = report
                break
    return result.messages
