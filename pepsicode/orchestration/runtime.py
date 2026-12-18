"""Host-side scheduling of committed launch intents."""

from __future__ import annotations

import json
import math
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from queue import Empty, SimpleQueue
from threading import Event, RLock

from pepsicode.core import session as sessions
from pepsicode.orchestration.coordinator import coordinator_turn
from pepsicode.orchestration.locks import (
    _HOST_SLOT_COND as _HOST_SLOT_COND,
)
from pepsicode.orchestration.locks import (
    _HOST_SLOT_LOCK as _HOST_SLOT_LOCK,
)
from pepsicode.orchestration.locks import (
    _own_lock as _own_lock,
)
from pepsicode.orchestration.locks import (
    _release_host_slot,
    _try_acquire_host_slot,
    _wait_for_host_slot,
)
from pepsicode.orchestration.locks import (
    own_session as own_session,
)
from pepsicode.orchestration.locks import (
    own_workspace as own_workspace,
)
from pepsicode.orchestration.store import (
    cancel_queued,
    claim_activation,
    claim_launch,
    recover_launches,
    request_stop,
    settle_launch,
)


def _pos_int(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _deliver_results(session, on_result, *, batch_reports=False):
    while True:
        task = session.task_control.get("task") or {}
        if task.get("status") not in {"active", "waiting_user"}:
            return
        state = session.task_control.get("orchestration") or {}
        identity = task["id"], task["revision"]
        pending = [
            e for e in state.get("events", []) if e["state"] == "pending" and (e["task_id"], e["revision"]) == identity
        ]
        if not pending or (
            batch_reports
            and task["status"] == "active"
            and all(e["kind"] == "result_ready" for e in pending)
            and any(
                (i["task_id"], i["revision"]) == identity and i["state"] in {"queued", "starting", "stop_requested"}
                for i in state["work"]
            )
        ):
            return
        first = pending[0]
        on_result(session, first["attempt_id"])
        if first["state"] == "pending":
            return


def run_pending(
    session_id,
    *,
    execute=None,
    worker=None,
    on_result=None,
    coordinate=None,
    start_turn=False,
    max_workers=None,
    is_read_only=lambda item: False,
    input_queue=None,
):
    if max_workers is not None:
        _pos_int(max_workers, "max_workers")
    if (execute is None) == (worker is None):
        raise ValueError("Supply one Worker executor")
    if (on_result is None) == (coordinate is None) or (start_turn and coordinate is None):
        raise ValueError("Supply one coordinator callback")
    with own_session(session_id):
        session = sessions.load_session(session_id)
        if session is None:
            raise ValueError("Orchestration session could not be loaded")
        with own_workspace(session.workspace):
            return run_owned(
                session,
                execute=execute,
                worker=worker,
                on_result=on_result,
                coordinate=coordinate,
                start_turn=start_turn,
                max_workers=max_workers,
                is_read_only=is_read_only,
                input_queue=input_queue,
                runtime=worker.runtime if worker is not None else None,
            )


def run_owned(
    session,
    *,
    execute=None,
    worker=None,
    on_result=None,
    coordinate=None,
    start_turn=False,
    max_workers=None,
    is_read_only=lambda item: False,
    input_queue=None,
    batch_results=False,
    prepare_coordinate=None,
    activation_limit=None,
    event_debounce_ms=None,
    event_max_delay_ms=None,
    runtime=None,
):
    orch = (runtime or {}).get("orchestration") or {}
    max_workers = _pos_int(orch.get("maxConcurrentWorkers", 3) if max_workers is None else max_workers, "max_workers")
    max_total_workers = orch.get("maxTotalActiveWorkers")
    if max_total_workers is not None:
        _pos_int(max_total_workers, "max_total_workers")
    activation_limit = _pos_int(
        orch.get("maxCoordinatorActivations", 20) if activation_limit is None else activation_limit, "activation_limit"
    )
    event_debounce_ms = orch.get("eventDebounceMs", 250) if event_debounce_ms is None else event_debounce_ms
    event_max_delay_ms = orch.get("eventMaxDelayMs", 1000) if event_max_delay_ms is None else event_max_delay_ms
    for name, value in (("event_debounce_ms", event_debounce_ms), ("event_max_delay_ms", event_max_delay_ms)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a non-negative finite number")
    if event_max_delay_ms < event_debounce_ms:
        raise ValueError("event_max_delay_ms must be >= event_debounce_ms")
    generation = uuid.uuid4().hex
    if recover_launches(session, generation=generation) or any(
        e["state"] == "recovery_pending" for e in session.task_control.get("orchestration", {}).get("effects", [])
    ):
        return False
    control = session.task_control
    task, state = control.get("task") or {}, control.get("orchestration") or {}
    prepared_process = worker is not None and worker.prepared_process
    if not prepared_process and any(
        i["state"] == "queued"
        and (i["task_id"], i["revision"]) == (task.get("id"), task.get("revision"))
        and i["work_id"] in state.get("environments", {})
        for i in state.get("work", [])
    ):
        raise RuntimeError("Managed worktree assignments require the M2 Worker process executor")
    sched_kw = dict(
        start_turn=start_turn,
        coordinate=coordinate,
        batch_results=batch_results,
        prepare_coordinate=prepare_coordinate,
        runtime=runtime,
        activation_limit=activation_limit,
        event_debounce_ms=event_debounce_ms,
        event_max_delay_ms=event_max_delay_ms,
        max_total_workers=max_total_workers,
    )
    if worker is None:
        _schedule(session, execute, on_result, max_workers, is_read_only, generation, **sched_kw)
    else:

        def parallel_safe(item):
            if (
                prepared_process
                and (
                    item["work_id"] in state.get("environments", {})
                    or (worker.isolation != "shared" and item["specification"].get("agent_type") == "general")
                )
                and not (worker.hooks and worker.hooks.has_command_actions())
            ):
                return True
            return worker.is_read_only(item)

        with worker.bind(session, generation=generation) as execute_worker:
            try:
                _schedule(
                    session,
                    execute_worker,
                    on_result,
                    max_workers,
                    parallel_safe,
                    generation,
                    scope=worker.scope,
                    input_queue=input_queue,
                    steering_safe=lambda: not (worker.hooks and worker.hooks.has_command_actions()),
                    launch_isolation=worker.isolation,
                    **sched_kw,
                )
            finally:
                if worker.scope.cancellation_event.is_set():
                    cancel_queued(session)
    return True


def _collect_finished(ready, active, finished, debounce_ms, max_delay_ms):
    while len(finished) < len(active):
        try:
            extra = ready.get_nowait()
        except Empty:
            break
        if extra is None:
            break
        finished.append(extra)
    debounce, deadline = debounce_ms / 1000.0, time.monotonic() + max_delay_ms / 1000.0
    while debounce > 0 and len(finished) < len(active) and (remaining := deadline - time.monotonic()) > 0:
        try:
            extra = ready.get(timeout=min(debounce, remaining))
        except Empty:
            break
        if extra is None:
            break
        finished.append(extra)
    return finished


class _WorkerControls:
    def __init__(self, session):
        self.session, self.stops, self.ready, self.lock, self.open = session, {}, SimpleQueue(), RLock(), True

    def cancel(self, task_id, revision, attempt_id):
        with self.lock:
            if not self.open:
                raise ValueError("No active orchestration run")
            state = request_stop(self.session, task_id=task_id, revision=revision, attempt_id=attempt_id)
            if state == "stop_requested":
                self.stops[attempt_id].set()
            return state

    def user_stop(self, trace_id):
        with self.lock, self.session._tree_lock:
            control = self.session.task_control
            task = control.get("task") or {}
            item = next(
                (i for i in (control.get("orchestration") or {}).get("work", []) if i["trace_id"] == trace_id), None
            )
            if item is None:
                raise ValueError("No Worker matches this trace ID")
            return self.cancel(task.get("id"), task.get("revision"), item["attempt_id"])

    @contextmanager
    def bind(self, input_queue):
        with input_queue.wake_on_steering(lambda: self.ready.put(None), stop_worker=self.user_stop):
            try:
                yield
            finally:
                with self.lock:
                    self.open = False


def _current_revision_rows(session, key):
    task = session.task_control.get("task") or {}
    identity = task.get("id"), task.get("revision")
    return (
        row
        for row in (session.task_control.get("orchestration") or {}).get(key, [])
        if (row["task_id"], row["revision"]) == identity
    )


def _has_pending_launch(session):
    pending_ids = {row["attempt_id"] for row in _current_revision_rows(session, "work") if row["state"] == "queued"}
    return any(
        e["state"] == "pending" and e["attempt_id"] in pending_ids
        for e in (session.task_control.get("orchestration") or {}).get("effects", [])
    )


class _SchedulerState:
    def __init__(self, session, execute, generation, scope, controls, is_read_only, max_total_workers):
        self.session, self.execute, self.generation = session, execute, generation
        self.scope, self.controls, self.is_read_only = scope, controls, is_read_only
        self.max_total_workers, self.active, self.failure = max_total_workers, {}, None

    def can_continue(self):
        return self.scope is None or not (self.scope.cancellation_event.is_set() or self.scope.has_unknown)

    def eligible(self, candidate):
        return not self.active or (
            all(parallel for _, parallel in self.active.values()) and self.is_read_only(candidate)
        )

    def settle(self, attempt_id, outcome, summary):
        settled = settle_launch(
            self.session, attempt_id=attempt_id, generation=self.generation, outcome=outcome, summary=summary
        )
        return settled and any(e["attempt_id"] == attempt_id for e in _current_revision_rows(self.session, "events"))

    def prepare(self, candidate, isolation, worker_timeout):
        from pepsicode.orchestration.environment import prepare_owned

        try:
            prepare_owned(
                self.session, candidate["work_id"], scope=self.scope, isolation=isolation, worker_timeout=worker_timeout
            )
            return True, None
        except (ValueError, RuntimeError, OSError) as error:
            if self.scope is not None and self.scope.has_unknown:
                self.failure = error
                return False, None
            attempt_id, claimed = candidate["attempt_id"], None
            with self.controls.lock:
                if self.can_continue():
                    claimed = claim_launch(
                        self.session, generation=self.generation, eligible=lambda row: row["attempt_id"] == attempt_id
                    )
            if claimed is None:
                self.failure = error
                return False, None
            denied = isinstance(error, PermissionError)
            evidence = json.dumps(
                {
                    "stage": "prepare",
                    "class": "permission" if denied else "environment",
                    "check": "prepare_owned",
                    "output": str(error)[:1000],
                },
                ensure_ascii=False,
            )
            settled = self.settle(attempt_id, "blocked" if denied else "failed", evidence)
            return False, attempt_id if settled else None

    def launch(self, pool, candidate):
        if not _try_acquire_host_slot(self.max_total_workers):
            return False
        item, submitted = None, False
        try:
            with self.controls.lock:
                if self.can_continue():
                    item = claim_launch(
                        self.session,
                        generation=self.generation,
                        eligible=lambda row: self.eligible(row)
                        and (candidate is None or candidate["attempt_id"] == row["attempt_id"]),
                    )
                    if item is not None and self.scope is not None:
                        stop = self.controls.stops[item["attempt_id"]] = Event()
            if item is None:
                return bool(candidate and candidate["state"] == "cancelled")
            future = pool.submit(self.execute, item) if self.scope is None else pool.submit(self.execute, item, stop)
            submitted = True
        finally:
            if not submitted:
                _release_host_slot()
        self.active[future] = (item["attempt_id"], self.is_read_only(item))
        future.add_done_callback(self.controls.ready.put)
        return True

    def fill_slots(self, pool, max_workers, isolation, worker_timeout):
        wake = []
        while self.failure is None and self.can_continue() and len(self.active) < max_workers:
            candidate = None
            if isolation != "shared":
                candidate = next(
                    (row for row in _current_revision_rows(self.session, "work") if row["state"] == "queued"), None
                )
                if candidate and self.eligible(candidate) and candidate["specification"]["agent_type"] == "general":
                    prepared, attempt_id = self.prepare(candidate, isolation, worker_timeout)
                    if attempt_id is not None:
                        wake.append(attempt_id)
                    if not prepared:
                        continue
            if not self.launch(pool, candidate):
                break
        return wake

    def settle_finished(self, finished):
        wake = []
        for future in finished:
            attempt_id, _ = self.active.pop(future)
            try:
                if self.settle(attempt_id, *future.result()) and self.failure is None:
                    wake.append(attempt_id)
            except Exception as error:
                if self.failure is None:
                    self.failure = error
            finally:
                with self.controls.lock:
                    self.controls.stops.pop(attempt_id, None)
                _release_host_slot()
        return wake


def _schedule(
    session,
    execute,
    on_result,
    max_workers,
    is_read_only,
    generation,
    *,
    start_turn,
    coordinate,
    scope=None,
    input_queue=None,
    steering_safe=lambda: True,
    batch_results=False,
    prepare_coordinate=None,
    runtime=None,
    launch_isolation="shared",
    activation_limit=20,
    event_debounce_ms=250,
    event_max_delay_ms=1000,
    max_total_workers=None,
):
    controls = _WorkerControls(session)
    state = _SchedulerState(session, execute, generation, scope, controls, is_read_only, max_total_workers)
    worker_timeout = ((runtime or {}).get("orchestration") or {}).get("workerTimeoutSeconds", 300)

    def notify(session, attempt_id):
        if not state.can_continue() or (
            scope is not None and attempt_id is not None and not claim_activation(session, limit=activation_limit)
        ):
            return
        if coordinate is None:
            on_result(session, attempt_id)
            return
        if prepare_coordinate is not None:
            prepare_coordinate(session)
        with coordinator_turn(
            session,
            cancel=controls.cancel if scope is not None else None,
            admitted_only=prepare_coordinate is not None,
            require_deliverable=prepare_coordinate is not None,
            runtime=runtime,
            workspace_owned=True,
        ) as tools:
            coordinate(session, tools, attempt_id)

    def deliver(attempt_ids):
        if state.failure is not None or not attempt_ids:
            return
        try:
            if batch_results:
                _deliver_results(session, notify, batch_reports=True)
            else:
                for attempt_id in attempt_ids:
                    notify(session, attempt_id)
        except Exception as error:
            state.failure = error

    steering = controls.bind(input_queue) if input_queue is not None else nullcontext()
    with steering, ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="orchestration") as pool:
        if start_turn and (session.task_control.get("task") or {}).get("status") == "active":
            notify(session, None)
        _deliver_results(session, notify, batch_reports=batch_results)
        while True:
            if (
                state.failure is None
                and state.can_continue()
                and input_queue is not None
                and input_queue.has_steering
                and (not state.active or steering_safe())
            ):
                try:
                    notify(session, None)
                except Exception as error:
                    state.failure = error
            prepare_wake = state.fill_slots(pool, max_workers, launch_isolation, worker_timeout)
            deliver(prepare_wake)
            if not state.active:
                if state.failure is not None:
                    raise state.failure
                if state.can_continue():
                    if prepare_wake:
                        continue
                    if max_total_workers is not None and _has_pending_launch(session):
                        _wait_for_host_slot(0.05)
                        continue
                return
            future = controls.ready.get()
            if future is None:
                continue
            finished = [future]
            if batch_results:
                _collect_finished(controls.ready, state.active, finished, event_debounce_ms, event_max_delay_ms)
            deliver(state.settle_finished(finished))
