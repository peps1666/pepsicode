from __future__ import annotations

import os
import sys
import time
import uuid
from typing import Any

from pepsicode.tooling import BackgroundTaskResult

_background_tasks: dict[str, dict[str, Any]] = {}


def _is_process_alive(pid: int) -> bool | None:
    if sys.platform == "win32":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = k32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                return exit_code.value == 259 if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) else None
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _refresh_record(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("status") == "running" and (pid := record.get("pid")) is not None:
        alive = _is_process_alive(pid)
        if alive is not True:
            record["status"] = "completed" if alive is False else "failed"
    return record


def register_background_shell_task(command: str, pid: int, cwd: str) -> BackgroundTaskResult:
    del cwd
    result = BackgroundTaskResult(
        taskId=f"task_{uuid.uuid4().hex[:8]}",
        type="local_bash",
        command=command,
        pid=pid,
        status="running",
        startedAt=int(time.time() * 1000),
    )
    _background_tasks[result.taskId] = {
        "taskId": result.taskId,
        "type": result.type,
        "command": result.command,
        "pid": result.pid,
        "status": result.status,
        "startedAt": result.startedAt,
        "label": command[:60],
    }
    return result


def list_background_tasks() -> list[dict[str, Any]]:
    return [_refresh_record(record) for record in _background_tasks.values()]
