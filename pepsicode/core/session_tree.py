"""Conversation branches share a workspace; no operation here changes project files."""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from pepsicode.core.session import SessionData

_recording: ContextVar = ContextVar("session_recording", default=None)


def current_session():
    return _recording.get()


def validate_tree(tree: dict) -> None:
    if tree == {}:
        return
    if not isinstance(tree, dict) or tree.get("version") != 1 or not isinstance(tree.get("nodes"), list):
        raise ValueError("Invalid session tree")
    seen: set[str] = set()
    for node in tree["nodes"]:
        if not isinstance(node, dict):
            raise ValueError("Invalid session tree node")
        eid, parent = node.get("id"), node.get("parent_id")
        if not isinstance(eid, str) or not eid or eid in seen:
            raise ValueError("Invalid session tree ID")
        if parent is not None and (not isinstance(parent, str) or parent not in seen):
            raise ValueError("Invalid session tree parent")
        if not isinstance(node.get("message"), dict) or not isinstance(node["message"].get("role"), str):
            raise ValueError("Invalid session tree message")
        seen.add(eid)
    if (leaf := tree.get("leaf_id")) is not None and (not isinstance(leaf, str) or leaf not in seen):
        raise ValueError("Invalid session tree leaf")


def _index(session: SessionData) -> dict:
    nodes = session.tree.get("nodes", [])
    if (
        getattr(session, "_node_index_nodes", None) is nodes
        and isinstance(idx := getattr(session, "_node_index", None), dict)
        and len(idx) == len(nodes)
    ):
        return idx
    idx = {n["id"]: n for n in nodes}
    session._node_index_nodes, session._node_index = nodes, idx  # type: ignore[attr-defined]
    return idx


def _invalidate_node_index(session: SessionData) -> None:
    session._node_index_nodes = session._node_index = None  # type: ignore[attr-defined]


def record_messages(session: SessionData, messages: Sequence[Any]) -> None:
    with session._tree_lock:
        if not session.tree:
            session.tree = {"version": 1, "nodes": [], "leaf_id": None}
            _invalidate_node_index(session)
        index, parent, nodes = _index(session), session.tree["leaf_id"], session.tree["nodes"]
        for msg in messages:
            if msg.get("role") == "system":
                continue
            if (eid := msg.get("entryId")) in index:
                stored = index[eid]["message"]
                for k in ("source", "task", "verification", "finishReason", "isError", "turnStatus"):
                    if k in msg and stored.get(k) != msg[k]:
                        stored[k] = copy.deepcopy(msg[k])
                parent = eid
                continue
            eid = msg["entryId"] = uuid.uuid4().hex
            node = {"id": eid, "parent_id": parent, "message": copy.deepcopy(msg)}
            nodes.append(node)
            index[eid] = node
            parent = eid
        session.tree["leaf_id"], session.messages = parent, list(messages)


def checkpoint_messages(messages: Sequence[Any]) -> None:
    from pepsicode.execution.runtime import current_scope

    scope = current_scope()
    if scope is not None and scope.parent_task_id is not None:
        return
    if (session := _recording.get()) is not None:
        record_messages(session, messages)


def previous_execution(runtime: dict) -> dict | None:
    session = _recording.get()
    return session.execution_state if session is not None else runtime.get("_lastExecution")


def checkpoint_execution(state: dict) -> None:
    if (session := _recording.get()) is not None:
        from pepsicode.core.session import save_session

        with session._tree_lock:
            session.execution_state = copy.deepcopy(state)
            if session.agent_traces.has_records():
                session.agent_traces.touch()
            save_session(session)


@contextmanager
def recording_session(session: SessionData | None):
    token = _recording.set(session)
    try:
        yield
    finally:
        _recording.reset(token)


def branch_path(session: SessionData, leaf_id: str | None = None) -> list[dict]:
    index, current = _index(session), session.tree.get("leaf_id") if leaf_id is None else leaf_id
    path, seen = [], set()
    while current is not None:
        if current in seen or current not in index:
            raise ValueError("Invalid session tree: broken or circular parent link")
        seen.add(current)
        node = index[current]
        path.append(node)
        current = node["parent_id"]
    return list(reversed(path))


def _is_user(node: dict) -> bool:
    return node["message"].get("role") == "user" and not node["message"].get("internal")


def resolve_entry(session: SessionData, entry_id: str | None, *, user_only: bool = False) -> dict:
    if entry_id is None:
        if not (matches := [n for n in branch_path(session) if _is_user(n)]):
            raise ValueError("No user message is available")
        return matches[-1]
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError("A message entry ID is required")
    matches = [n for n in session.tree.get("nodes", []) if n["id"].startswith(entry_id.strip())]
    if len(matches) != 1:
        raise ValueError("Message entry ID was not found or is ambiguous")
    if user_only and not _is_user(matches[0]):
        raise ValueError("Select a user message")
    return matches[0]


def checkout_entry(session: SessionData, entry_id: str, *, preserve_task: bool = False) -> str:
    with session._tree_lock:
        record_messages(session, session.messages)
        node = resolve_entry(session, entry_id)
        if node["message"].get("role") not in {"user", "assistant"} or node["message"].get("internal"):
            raise ValueError("Select a user message or a complete assistant response")
        path, draft = branch_path(session, node["id"]), ""
        if _is_user(node):
            draft, path = node["message"].get("displayContent", node["message"].get("content", "")), path[:-1]
        pending: set[str] = set()
        for item in path:
            msg = item["message"]
            if msg.get("role") == "assistant_tool_call":
                pending.add(msg["toolUseId"])
            elif msg.get("role") == "tool_result":
                pending.discard(msg["toolUseId"])
        if pending:
            raise ValueError("Cannot continue inside an unfinished tool batch")
        system = [
            copy.deepcopy(m) for m in session.messages if m.get("role") == "system" and not m.get("_compaction_marker")
        ]
        session.tree["leaf_id"] = path[-1]["id"] if path else None
        session.messages = [
            *system,
            *(copy.deepcopy(i["message"]) for i in path if i["message"].get("role") != "assistant_thinking"),
        ]
        session.transcript_entries = []
        if session.verification_state:
            session.verification_state = {**session.verification_state, "last_report": None}
        if not preserve_task and session.task_control.get("task"):
            session.task_control.setdefault("task_history", []).append(session.task_control.pop("task"))
        if session.agent_traces.has_records():
            session.agent_traces.touch()
        return draft


def prepare_regeneration(session: SessionData, entry_id: str | None = None) -> dict:
    with session._tree_lock:
        record_messages(session, session.messages)
        node = resolve_entry(session, entry_id, user_only=True)
        prompt, task = copy.deepcopy(node["message"]), session.task_control.get("task")
        checkout_entry(
            session, node["id"], preserve_task=bool(task and prompt.get("source", {}).get("id") in task["inputs"])
        )
        prompt.pop("entryId", None)
        return cast(dict[Any, Any], prompt)


def copy_session(session: SessionData, *, entry_id: str | None = None, clone: bool = False):
    from pepsicode.core.session import create_new_session

    with session._tree_lock:
        record_messages(session, session.messages)
        child = create_new_session(session.workspace)
        for name in (
            "messages",
            "history",
            "permissions_summary",
            "skills",
            "mcp_servers",
            "model_settings",
            "profile",
            "verification_state",
            "execution_state",
            "task_control",
            "loaded_tools",
            "tree",
        ):
            setattr(child, name, copy.deepcopy(getattr(session, name)))
        child.access_mode, child.permission_mode, child.plan_file_path = (
            session.access_mode,
            session.permission_mode,
            session.plan_file_path,
        )
        child.parent_session_id, child.parent_entry_id = session.session_id, session.tree.get("leaf_id")
        child.task_control = {"todos": copy.deepcopy(session.task_control.get("todos", []))}
        draft = ""
        if not clone:
            node = resolve_entry(session, entry_id, user_only=True)
            child.parent_entry_id, draft = node["id"], checkout_entry(child, node["id"])
        child.tree["nodes"] = copy.deepcopy(branch_path(child))
        _invalidate_node_index(child)
        child.transcript_entries = []
        return child, draft


def tree_view(session: SessionData) -> dict:
    with session._tree_lock:
        record_messages(session, session.messages)
        active = {n["id"] for n in branch_path(session)}
        depths: dict[str | None, int] = {}
        rows: list[dict[str, Any]] = []
        for node in session.tree["nodes"]:
            depths[node["id"]] = depths.get(node["parent_id"], -1) + 1
            msg = node["message"]
            if msg.get("role") in {"user", "assistant"} and not msg.get("internal"):
                rows.append(
                    {
                        "id": node["id"],
                        "parent_id": node["parent_id"],
                        "role": msg["role"],
                        "preview": str(msg.get("displayContent", msg.get("content", "")))[:180],
                        "depth": depths[node["id"]],
                        "active": node["id"] in active,
                    }
                )
        return {"nodes": rows, "leaf_id": session.tree["leaf_id"], "parent_session_id": session.parent_session_id}


def format_tree(session: SessionData, *, users_only: bool = False) -> str:
    view = tree_view(session)
    lines = ["Conversation tree — shared working directory; files are not restored."]
    for n in view["nodes"]:
        if not (users_only and n["role"] != "user"):
            m = "*" if n["id"] == view["leaf_id"] else "+" if n["active"] else " "
            lines.append(
                f"{m} {n['id'][:8]} {'  ' * min(n['depth'], 6)}{n['role']}: {n['preview'].replace(chr(10), ' ')}"
            )
    lines.append(
        "/tree <id>: continue here; /fork <user-id>: new session; /clone: copy active branch; /retry: regenerate"
    )
    return "\n".join(lines)


def rebuild_transcript(session: SessionData) -> None:
    entries: list[dict[str, Any]] = []
    for msg in session.messages:
        role = msg.get("role")
        if msg.get("internal") or role in {"system", "assistant_thinking"}:
            continue
        if role in {"user", "assistant", "assistant_progress"}:
            entries.append(
                {
                    "id": len(entries) + 1,
                    "kind": "progress" if role == "assistant_progress" else role,
                    "body": msg.get("displayContent", msg.get("content", "")),
                }
            )
        elif role in {"assistant_tool_call", "tool_result"}:
            entries.append(
                {
                    "id": len(entries) + 1,
                    "kind": "tool",
                    "toolName": msg.get("toolName"),
                    "callId": msg.get("toolUseId"),
                    "body": json.dumps(msg.get("input"), ensure_ascii=False)
                    if role == "assistant_tool_call"
                    else msg.get("content", ""),
                    "status": "error" if msg.get("isError") else "success",
                }
            )
    session.transcript_entries = entries
