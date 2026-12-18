"""Thread-safe input admitted during an interactive agent run."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Literal

from pepsicode.input_limits import MAX_EXPANDED_INPUT_CHARACTERS, MAX_INPUT_CHARACTERS, MAX_PENDING_INPUTS
from pepsicode.logging_config import get_logger
from pepsicode.types import ChatMessage

logger = get_logger("input_queue")
InputMode = Literal["steer", "follow_up"]


@dataclass(frozen=True)
class QueuedInput:
    id: str
    content: str
    mode: InputMode
    display_content: str | None = None
    command_path: str | None = None
    answer_to: tuple[str, ...] = ()
    external: bool = False

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id or self.mode not in {"steer", "follow_up"}:
            raise ValueError("Invalid queued input identity")
        if (
            not isinstance(self.content, str)
            or not self.content.strip()
            or len(self.content) > MAX_EXPANDED_INPUT_CHARACTERS
        ):
            raise ValueError("Invalid queued input content")
        if self.display_content is not None and (
            not isinstance(self.display_content, str) or len(self.display_content) > MAX_INPUT_CHARACTERS
        ):
            raise ValueError("Invalid queued input display text")
        if self.command_path is not None and not isinstance(self.command_path, str):
            raise ValueError("Invalid queued command source")
        if (
            not isinstance(self.answer_to, (tuple, list))
            or len(self.answer_to) > 12
            or any(not isinstance(i, str) or not 0 < len(i) <= 128 for i in self.answer_to)
            or len(set(self.answer_to)) != len(self.answer_to)
            or (self.answer_to and self.mode != "steer")
        ):
            raise ValueError("Invalid queued question IDs")
        object.__setattr__(self, "answer_to", tuple(self.answer_to))

    def payload(self):
        res = asdict(self)
        if not self.answer_to:
            res.pop("answer_to")
        if not self.external:
            res.pop("external")
        return res

    def message(self) -> ChatMessage:
        src: dict = (
            {"kind": "external-event", "id": self.id}
            if self.external
            else {
                "kind": "steering" if self.mode == "steer" else "human",
                "id": self.id,
                "mode": self.mode,
                **({"answerTo": list(self.answer_to)} if self.answer_to else {}),
            }
        )
        msg: ChatMessage = {"role": "user", "content": self.content, "source": src}
        if self.display_content is not None:
            msg["displayContent"] = self.display_content
        if self.command_path is not None:
            msg["commandPath"] = self.command_path
        if self.external:
            msg["internal"] = True
        return msg


class TurnInputQueue:
    def __init__(self) -> None:
        self._lock, self._pending, self._accepting = threading.RLock(), [], False
        self._listener: Callable[[dict], None] | None = None
        self._session = None
        self._claimed: dict[str, QueuedInput] = {}
        self._returned: list[QueuedInput] = []
        self._returned_notified: set[str] = set()
        self._steering_wakeup: Callable[[], None] | None = None
        self._worker_stop: Callable[[str], str] | None = None

    @contextmanager
    def wake_on_steering(self, callback, *, stop_worker):
        with self._lock:
            self._steering_wakeup, self._worker_stop = callback, stop_worker
        try:
            yield
        finally:
            with self._lock:
                self._steering_wakeup = self._worker_stop = None

    def stop_worker(self, trace_id: str) -> str:
        with self._lock:
            cb = self._worker_stop
        if cb is None:
            raise ValueError("No active orchestration run")
        return cb(trace_id)

    @property
    def has_steering(self):
        with self._lock:
            return any(i.mode == "steer" for i in self._pending)

    def bind_session(self, session):
        with self._lock:
            if session is self._session:
                return
            if self._accepting and self._session is not None:
                raise ValueError("Cannot switch the durable inbox while it is running")
            saved = session.task_control.get("inbox", {})
            admitted = {m.get("source", {}).get("id") for m in session.messages} | {
                n["message"].get("source", {}).get("id") for n in session.tree.get("nodes", [])
            }
            pending = [QueuedInput(**i) for i in saved.get("pending", [])] + [
                QueuedInput(**i) for i in saved.get("claimed", []) if i["id"] not in admitted
            ]
            if len({i.id for i in pending}) != len(pending):
                raise ValueError("Duplicate persisted inbox identity")
            unbound = self._session is None
            self._session = session
            self._pending = pending + self._pending if unbound else pending
            self._claimed, self._returned, self._returned_notified = (
                {},
                [QueuedInput(**i) for i in saved.get("returned", [])],
                set(),
            )

    @contextmanager
    def _mutation(self):
        with self._lock:
            before = (list(self._pending), dict(self._claimed), list(self._returned), self._accepting, self._listener)
            try:
                yield
            except BaseException:
                self._pending, self._claimed, self._returned, self._accepting, self._listener = before
                raise

    def _persist(self):
        if self._session is None:
            return
        from pepsicode.core.task_control import edit_control
        from pepsicode.core.task_intent import apply_user_instruction, return_user_instructions

        with edit_control(session=self._session) as control:
            control["inbox"] = {
                "pending": [i.payload() for i in self._pending],
                "claimed": [i.payload() for i in self._claimed.values()],
                "returned": [i.payload() for i in self._returned],
            }
            if task := control.get("task"):
                for i in self._pending:
                    if i.mode == "steer" and not i.external:
                        apply_user_instruction(task, i.id, i.content, delivered=False)
                return_user_instructions(task, {i.id for i in self._returned})

    def acknowledge(self, items):
        with self._mutation():
            for i in items:
                self._claimed.pop(i.id, None)
            self._persist()

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def start(self, listener: Callable[[dict], None] | None = None) -> None:
        with self._mutation():
            if self._accepting:
                raise ValueError("An input queue is already running")
            self._listener, self._accepting = listener, True
            self._publish()
            if self._returned:
                self._publish(returned=self._returned, remember_returned=False)

    def enqueue(
        self,
        content: str,
        mode: InputMode = "steer",
        *,
        display_content: str | None = None,
        command_path: str | None = None,
        answer_to=(),
        external_id: str | None = None,
    ) -> QueuedInput | None:
        if not isinstance(content, str) or not (content := content.strip()):
            raise ValueError("Input must contain text")
        if mode not in ("steer", "follow_up"):
            raise ValueError("Input mode must be steer or follow_up")
        if content.startswith("/") and command_path is None:
            raise ValueError("Run slash commands after the current task finishes")
        limit = MAX_EXPANDED_INPUT_CHARACTERS if command_path is not None else MAX_INPUT_CHARACTERS
        if len(content) > limit:
            raise ValueError(f"Queued input exceeds {limit} characters")
        if display_content is not None and len(display_content) > MAX_INPUT_CHARACTERS:
            raise ValueError(f"Queued invocation exceeds {MAX_INPUT_CHARACTERS} characters")
        with self._mutation():
            if external_id is not None:
                if existing := next(
                    (i for i in [*self._pending, *self._claimed.values()] if i.id == external_id), None
                ):
                    return existing
                if self._session and any(
                    n["message"].get("source", {}).get("id") == external_id for n in self._session.tree.get("nodes", [])
                ):
                    return None
            if not self._accepting:
                raise ValueError("The task is finishing; send this input as a new task")
            if len(self._pending) >= MAX_PENDING_INPUTS:
                raise ValueError(f"The input queue is full ({MAX_PENDING_INPUTS} messages)")
            item = QueuedInput(
                external_id or uuid.uuid4().hex,
                content,
                mode,
                display_content,
                command_path,
                answer_to,
                external=external_id is not None,
            )
            if item.answer_to:
                self._check_question_targets(item)
            self._pending.append(item)
            self._publish()
            if mode == "steer" and self._steering_wakeup is not None:
                self._steering_wakeup()
            return item

    def _check_question_targets(self, item):
        if self._worker_stop is None or self._session is None:
            raise ValueError("Wait for the current turn before answering a Worker")
        from pepsicode.core.task_control import pending_questions

        with self._session._tree_lock:
            ctrl = self._session.task_control
            tid = (ctrl.get("task") or {}).get("id")
            waiting = {
                r["trace_id"]
                for r in (ctrl.get("orchestration") or {}).get("work", [])
                if r["task_id"] == tid and r["state"] == "waiting_user"
            }
            pending = {q["id"] for q in pending_questions(ctrl, tid) if q.get("trace_id") in waiting}
        reserved = {k for e in [*self._pending, *self._claimed.values()] for k in e.answer_to}
        if not set(item.answer_to) <= pending - reserved:
            raise ValueError("A question is no longer pending or already has a queued answer")

    def take_steering(self) -> list[QueuedInput]:
        with self._mutation():
            if selected := [i for i in self._pending if i.mode == "steer"]:
                self._pending = [i for i in self._pending if i.mode != "steer"]
                self._publish(delivered=selected)
            return selected

    def next_or_close(self) -> list[QueuedInput]:
        with self._mutation():
            if selected := [i for i in self._pending if i.mode == "steer"]:
                self._pending = [i for i in self._pending if i.mode != "steer"]
            elif self._pending:
                selected = [self._pending.pop(0)]
            else:
                self._accepting = False
            self._publish(delivered=selected)
            return selected

    def remove(self, item_id: str) -> bool:
        with self._mutation():
            if not (selected := [i for i in self._pending if i.id == item_id]):
                return False
            self._pending = [i for i in self._pending if i.id != item_id]
            self._publish(returned=selected)
            return True

    def close(self) -> None:
        with self._mutation():
            if not self._accepting and not self._pending:
                return
            self._accepting = False
            returned = [i for i in self._pending if not i.external]
            self._pending = [i for i in self._pending if i.external]
            self._publish(returned=returned)

    def _publish(self, *, delivered=(), returned=(), remember_returned=True) -> None:
        for i in delivered:
            self._claimed[i.id] = i
        if remember_returned:
            known = {i.id for i in self._returned}
            self._returned.extend(i for i in returned if i.id not in known)
        self._persist()
        returned = [i for i in returned if i.id not in self._returned_notified]
        self._returned_notified.update(i.id for i in returned)
        if self._listener is not None:
            try:
                self._listener(
                    {
                        "accepting": self._accepting,
                        "pending": [i.payload() for i in self._pending],
                        "delivered": [i.payload() for i in delivered],
                        "returned": [i.payload() for i in returned],
                    }
                )
            except Exception:
                logger.exception("Input queue listener failed")
