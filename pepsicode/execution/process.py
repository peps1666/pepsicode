"""The policy-checked process launch point used by tools and capability providers."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from pepsicode.cancellation import TurnCancelledError
from pepsicode.execution.paths import resolve_tool_path
from pepsicode.execution.scope import current_scope, current_tool_context, run_policy_checkpoint
from pepsicode.execution.windows import popen_args, resolve_argv
from pepsicode.sandbox import SandboxPolicy
from pepsicode.sandbox.backend import SandboxUnavailableError
from pepsicode.sandbox.types import SandboxMode
from pepsicode.subprocess_utils import WindowsProcessJob, hide_window_kwargs
from pepsicode.tooling_types import ToolContext

logger = logging.getLogger(__name__)
_GIT_MUTATING = {"commit", "config", "worktree", "merge", "rebase", "push", "reset", "clean", "add"}


class ManagedProcesses:
    """Track subprocesses owned by one permission/session instance."""

    def __init__(self):
        self.lock, self.children = threading.RLock(), set()

    def close(self):
        with self.lock:
            children = list(self.children)
            self.children.clear()
        failures = []
        for proc in children:
            job = getattr(proc, "_pepsi_job", None)
            try:
                with proc._pepsi_stop_lock:
                    try:
                        stop(proc, job)
                    finally:
                        if job is not None:
                            job.close()
            except Exception as error:
                failures.append(error)
        if failures:
            raise failures[0]


def _context(context, cwd):
    if context is not None:
        scope = getattr(context, "execution", None) or current_scope()
        if scope and context.permissions is None:
            context.permissions = scope.permissions
        if scope and context.cancellation_event is None:
            context.cancellation_event = scope.cancellation_event
        return context
    if (ctx := current_tool_context()) is not None:
        return _context(ctx, cwd)
    scope = current_scope()
    return ToolContext(
        str(scope.cwd if scope else cwd or Path.cwd()),
        permissions=scope.permissions if scope else None,
        cancellation_event=scope.cancellation_event if scope else None,
        execution=scope,
    )


def checked_argv(argv, *, context=None, cwd=None, reason=None, environment=None):
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(i, str) and "\0" not in i for i in argv):
        raise ValueError("Process execution requires a non-empty literal argv")
    context = _context(context, cwd)
    scope = getattr(context, "execution", None) or current_scope()
    if scope:
        scope.check_cancelled()
        if scope.has_unknown:
            raise PermissionError("Resolve the previous unknown operation before starting more processes")
    if context.cancellation_event is not None and context.cancellation_event.is_set():
        raise TurnCancelledError("Process cancelled before dispatch")
    perms = context.permissions
    op_guard = (
        perms.operation()
        if perms is not None and hasattr(perms, "_operation_paths") and perms._operation_paths.get() is None
        else nullcontext()
    )
    with op_guard:
        target = resolve_tool_path(context, str(cwd or context.cwd), "command_cwd")
        actual = resolve_argv(list(argv), target, environment if environment is not None else dict(os.environ))
        enforcement = "none"
        if perms is not None:
            mode = perms.mode
            cmd = Path(actual[0]).name.lower()
            force = reason or "Run a local program with the current user's process permissions"
            if cmd in {"docker", "docker.exe", "sed", "sed.exe", "rg", "rg.exe"}:
                force = force or "This command can execute code or affect external resources"
            if cmd in {"git", "git.exe"} and any(a in _GIT_MUTATING for a in actual[1:]):
                force = force or "This Git operation changes repository or external state"
            outcome = perms.check_command(
                actual[0],
                actual[1:],
                str(target),
                force_prompt_reason=force,
                environment=environment,
                verification=context.for_verification,
            )
            if outcome.is_denied or outcome.is_unavailable:
                raise PermissionError(outcome.denial_message(scope="process"))
            policy = SandboxPolicy(
                getattr(perms, "process_sandbox_mode", SandboxMode.DANGER_FULL_ACCESS), perms.workspace_root
            )
            backend = perms.sandbox
            if scope and scope.worker_sandbox:
                backend = scope.worker_sandbox
                policy = SandboxPolicy(SandboxMode.WORKSPACE_WRITE, scope.workspace_boundary, cwd=str(target))
            confined = backend.confine(actual, policy)
            if policy.mode != SandboxMode.DANGER_FULL_ACCESS and confined.enforcement != "full":
                raise SandboxUnavailableError("Requested process confinement is unavailable; command not started")
            actual, enforcement = confined.argv, confined.enforcement
            if perms.mode != mode:
                raise PermissionError("Permissions changed during process approval")
            if resolve_tool_path(context, str(cwd or context.cwd), "command_cwd") != target:
                raise PermissionError("Process working directory changed during approval")
    if scope:
        scope.check_cancelled()
        run_policy_checkpoint(scope, kind="command", argv=actual, path=str(target))
    if context.cancellation_event is not None and context.cancellation_event.is_set():
        raise TurnCancelledError("Process cancelled before dispatch")
    return actual, str(target), context, enforcement


def Popen(argv, *, context=None, reason=None, persistent=False, **kwargs):  # noqa: N802
    if kwargs.pop("shell", False):
        raise ValueError("Shell strings must be represented by an explicit shell argv")
    if kwargs.get("executable") is not None or kwargs.get("preexec_fn") is not None:
        raise ValueError("Process executable overrides and preexec hooks bypass reviewed argv")
    if kwargs.get("start_new_session") is False:
        raise ValueError("Processes must belong to an owned process group")
    context = _context(context, kwargs.get("cwd"))
    scope = getattr(context, "execution", None) or current_scope()
    if persistent and scope is not None and not scope.allow_background_processes:
        raise PermissionError("Persistent commands are unavailable in managed Worker attempts")
    if scope is not None and scope.process_environment is not None:
        kwargs["env"] = dict(scope.process_environment)
    elif kwargs.get("env") is None:
        kwargs["env"] = dict(os.environ)
    actual, cwd, context, enforcement = checked_argv(
        argv, context=context, cwd=kwargs.pop("cwd", None), reason=reason, environment=kwargs["env"]
    )
    if scope:
        scope.record("process/prepared", argv=actual, cwd=cwd, enforcement=enforcement)
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    else:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(popen_args(actual), cwd=cwd, **hide_window_kwargs(kwargs))
    proc._pepsi_stop_lock, proc._pepsi_job = threading.RLock(), None
    try:
        if os.name == "nt":
            proc._pepsi_job = WindowsProcessJob(proc)
        if scope:
            scope.record("process/started", pid=proc.pid, argv=actual, persistent=persistent, enforcement=enforcement)
        if context.permissions is not None and hasattr(context.permissions, "_processes"):
            with context.permissions._process_lock:
                context.permissions._processes.add(proc)
        if persistent:
            threading.Thread(target=_watch_background, args=(proc, context, scope), daemon=True).start()
    except BaseException:
        stop(proc, proc._pepsi_job)
        if proc._pepsi_job is not None:
            proc._pepsi_job.close()
        raise
    return proc


def stop(process, job=None, *, drain=True):
    lock = getattr(process, "_pepsi_stop_lock", None)
    with lock if lock is not None else nullcontext():
        if os.name == "nt" and job is not None:
            job.terminate()
        elif os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                **hide_window_kwargs(),
            )
            if process.poll() is None:
                process.kill()
        if not drain:
            process.wait(timeout=5)
        elif process.poll() is None:
            process.communicate(timeout=5)


def release(process, context, *, drain=True):
    job = getattr(process, "_pepsi_job", None)
    try:
        if process.poll() is None:
            stop(process, job, drain=drain)
        if job is not None:
            job.terminate()
        elif os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        if job is not None:
            job.close()
        if context.permissions is not None and hasattr(context.permissions, "_processes"):
            with context.permissions._process_lock:
                context.permissions._processes.discard(process)


def _watch_background(process, context, scope):
    stopped, job = False, process._pepsi_job
    try:
        while process.poll() is None:
            if (context.cancellation_event is not None and context.cancellation_event.is_set()) or (
                scope is not None and scope.deadline is not None and time.monotonic() >= scope.deadline
            ):
                stopped = True
                stop(process, job)
                break
            time.sleep(0.05)
        if scope:
            state = "unknown" if stopped or process.returncode else "completed"
            scope.record(
                "background/settled",
                call_id=context.tool_use_id,
                pid=process.pid,
                state=state,
                exit_code=process.returncode,
            )
            if state == "unknown":
                scope.mark_unknown(context.tool_use_id, tool="background process", pid=process.pid)
    except Exception as error:
        if scope:
            scope.mark_unknown(context.tool_use_id, tool="background process", pid=process.pid)
        logger.warning("Background process outcome could not be committed: %s", type(error).__name__)
    finally:
        with process._pepsi_stop_lock:
            if job is not None:
                job.terminate()
                job.close()
        if context.permissions is not None and hasattr(context.permissions, "_processes"):
            with context.permissions._process_lock:
                context.permissions._processes.discard(process)
        if scope:
            scope.observe("background/end", pid=process.pid)


def run(argv, *, context=None, reason=None, timeout=None, capture_output=False, input=None, check=False, **kwargs):
    context = _context(context, kwargs.get("cwd"))
    scope = getattr(context, "execution", None) or current_scope()
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    kwargs["stdin"] = subprocess.PIPE if input is not None else kwargs.get("stdin", subprocess.DEVNULL)
    proc = Popen(argv, context=context, reason=reason, **kwargs)
    context.effect_state = "started"
    job = getattr(proc, "_pepsi_job", None)
    try:
        deadline = time.monotonic() + timeout if timeout is not None else None
        if scope and scope.deadline is not None:
            deadline = min(deadline, scope.deadline) if deadline is not None else scope.deadline
        first = True
        while True:
            if context.cancellation_event is not None and context.cancellation_event.is_set():
                stop(proc, job)
                context.effect_state = "unknown"
                raise TurnCancelledError("Command cancelled after dispatch; side effects may have occurred")
            if deadline is not None and time.monotonic() >= deadline:
                stop(proc, job)
                context.effect_state = "unknown"
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                stdout, stderr = proc.communicate(input if first else None, timeout=0.05)
                result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
                context.effect_state = "completed"
                if scope:
                    scope.record("process/settled", pid=proc.pid, exit_code=proc.returncode)
                if check:
                    result.check_returncode()
                return result
            except subprocess.TimeoutExpired:
                first = False
    finally:
        release(proc, context)
