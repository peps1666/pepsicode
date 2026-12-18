from __future__ import annotations

import socket
import threading
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps

_current_event: ContextVar[threading.Event | None] = ContextVar("turn_cancellation", default=None)


class TurnCancelledError(Exception):
    """The user stopped the current turn."""


def cancellation_event() -> threading.Event | None:
    return _current_event.get()


def raise_if_cancelled() -> None:
    if (event := cancellation_event()) is not None and event.is_set():
        raise TurnCancelledError("Task stopped by user.")


def cancellable_turn(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        token = _current_event.set(kwargs.get("cancellation_event") or cancellation_event())
        try:
            return function(*args, **kwargs)
        finally:
            _current_event.reset(token)

    return wrapped


@contextmanager
def cancellable_response(response):
    event, finished = cancellation_event(), threading.Event()

    def interrupt():
        while not finished.wait(0.05):
            if event.is_set():
                raw = getattr(getattr(response, "fp", None), "raw", None)
                if (conn := getattr(raw, "_sock", None)) is not None:
                    with suppress(OSError):
                        conn.shutdown(socket.SHUT_RDWR)
                with suppress(OSError):
                    response.close()
                return

    watcher = None
    if event is not None:
        watcher = threading.Thread(target=interrupt, daemon=True)
        watcher.start()
    try:
        raise_if_cancelled()
        yield response
        raise_if_cancelled()
    except Exception:
        raise_if_cancelled()
        raise
    finally:
        finished.set()
        if watcher is not None:
            watcher.join(timeout=0.2)
        with suppress(OSError):
            response.close()
