"""Lazy adapters to the host session for callers without injected callbacks."""

from __future__ import annotations

import copy


def session_task_snapshot():
    from pepsicode.core.task_control import _fallback_lock, owner, snapshot

    session, parent_control = owner()
    initial = snapshot()

    def read_parent():
        with session._tree_lock if session else _fallback_lock:
            return copy.deepcopy(session.task_control if session else parent_control)

    return initial, read_parent


def previous_execution(runtime):
    from pepsicode.core.session_tree import previous_execution

    return previous_execution(runtime)


def checkpoint_messages(messages):
    from pepsicode.core.session_tree import checkpoint_messages

    checkpoint_messages(messages)


def checkpoint_execution(state):
    from pepsicode.core.session_tree import checkpoint_execution

    checkpoint_execution(state)


def task_workspace_state(scope, workspace_root):
    from pepsicode.core.task_control import snapshot
    from pepsicode.core.workspace_state import task_paths, workspace_state

    task = snapshot().get("task")
    if not scope or scope.parent_task_id is not None or not task or task["status"] != "active":
        return None
    state = workspace_state(workspace_root, include_paths=task_paths(task), reason="command_task_grant")
    return task, state["digest"]


def command_fingerprint(inputs):
    from pepsicode.core.workspace_state import digest

    return digest(inputs)
