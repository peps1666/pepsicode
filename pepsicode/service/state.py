"""Durable service lifecycle state."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pepsicode.atomic_io import atomic_write_json as _atomic_write_json

SERVICE_STATE_VERSION = 1
_STATE_FILE, _STOP_FILE, _HEALTH_FILE = "service.json", "stopped.json", "health.json"


class ServiceStateError(RuntimeError):
    """Raised when the requested lifecycle transition is not allowed."""


def service_dir(workspace: str | Path) -> Path:
    return Path(workspace) / ".pepsi-code" / "service"


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, payload, trailing_newline=False, fsync=True)


def _read_json(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if not (handle := k32.OpenProcess(0x1000, False, pid)):
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_state(workspace: str | Path) -> dict | None:
    return _read_json(service_dir(workspace) / _STATE_FILE)


def running_service(workspace: str | Path) -> dict | None:
    state = read_state(workspace)
    return state if state and state.get("pid") and _pid_alive(int(state["pid"])) else None


def write_running_state(workspace: str | Path, *, port: int, token: str, execution_mode: str, generation=None) -> dict:
    previous = read_state(workspace)
    state = {
        "version": SERVICE_STATE_VERSION,
        "pid": os.getpid(),
        "generation": generation or uuid.uuid4().hex,
        "previous_generation": previous.get("generation") if previous else None,
        "port": int(port),
        "host": "127.0.0.1",
        "token_fingerprint": token_fingerprint(token),
        "execution_mode": execution_mode,
        "started_at": _now(),
    }
    atomic_write_json(service_dir(workspace) / _STATE_FILE, state)
    return state


def replace_state_on_exit(workspace: str | Path) -> None:
    if state := read_state(workspace):
        state["pid"], state["stopped_at"] = 0, _now()
        atomic_write_json(service_dir(workspace) / _STATE_FILE, state)


def read_manual_stop(workspace: str | Path) -> dict | None:
    return _read_json(service_dir(workspace) / _STOP_FILE)


def mark_manual_stop(workspace: str | Path, *, reason: str = "shutdown") -> dict:
    marker = {
        "version": SERVICE_STATE_VERSION,
        "stopped_at": _now(),
        "generation": (read_state(workspace) or {}).get("generation"),
        "reason": str(reason)[:200],
    }
    atomic_write_json(service_dir(workspace) / _STOP_FILE, marker)
    return marker


def clear_manual_stop(workspace: str | Path) -> bool:
    (path := service_dir(workspace) / _STOP_FILE).unlink(missing_ok=True)
    return not path.exists()


def ensure_start_allowed(workspace: str | Path, *, clear_stop: bool = False) -> None:
    if (marker := read_manual_stop(workspace)) is None:
        return
    if clear_stop:
        clear_manual_stop(workspace)
        return
    raise ServiceStateError(
        f"This workspace's service was stopped manually at {marker.get('stopped_at', 'unknown time')}; "
        "a watchdog must not restart it. Run `python -m pepsicode.service start --clear-stop` to authorize a new start."
    )


def read_health(workspace: str | Path) -> dict | None:
    return _read_json(service_dir(workspace) / _HEALTH_FILE)


def write_health(workspace: str | Path, health: dict) -> None:
    atomic_write_json(service_dir(workspace) / _HEALTH_FILE, health)
