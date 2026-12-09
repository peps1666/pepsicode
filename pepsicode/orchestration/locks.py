"""Host worker slots and cross-process orchestration locks."""

from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Condition, RLock

from pepsicode.core import session as sessions

_HOST_SLOT_LOCK = RLock()
_HOST_SLOT_COND = Condition(_HOST_SLOT_LOCK)
_HOST_ACTIVE_WORKERS = 0


def _try_acquire_host_slot(max_total_workers: int | None) -> bool:
    global _HOST_ACTIVE_WORKERS
    with _HOST_SLOT_COND:
        if max_total_workers is not None and max_total_workers <= _HOST_ACTIVE_WORKERS:
            return False
        _HOST_ACTIVE_WORKERS += 1
        return True


def _wait_for_host_slot(timeout: float = 0.05) -> None:
    with _HOST_SLOT_COND:
        _HOST_SLOT_COND.wait(timeout=timeout)


def _release_host_slot() -> None:
    global _HOST_ACTIVE_WORKERS
    with _HOST_SLOT_COND:
        _HOST_ACTIVE_WORKERS = max(0, _HOST_ACTIVE_WORKERS - 1)
        _HOST_SLOT_COND.notify_all()


@contextmanager
def _own_lock(path, resource):
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(f"Could not acquire orchestration ownership for {resource}") from error
        yield


def own_session(session_id):
    """Hold an OS lock for an orchestration host, including across processes."""
    path = sessions._session_file(session_id).with_suffix(".orchestration.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    return _own_lock(path, "session")


def own_workspace(workspace):
    """Reserve the real workspace for a single scheduling run."""
    root = Path(tempfile.gettempdir()) / "pepsicode-orchestration-locks"
    root.mkdir(exist_ok=True)
    identity = os.path.normcase(str(Path(workspace).resolve()))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return _own_lock(root / f"{digest}.lock", "workspace")
