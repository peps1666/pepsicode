"""Commit coordinator input and its delivery receipts in the same snapshot."""

from __future__ import annotations

import copy

from pepsicode.core.task_control import edit_control

_BATCH_LIMIT, _CONTEXT_LIMIT = 8, 12_000


def deliver_pending(session, *, batch_limit=_BATCH_LIMIT, context_limit=_CONTEXT_LIMIT):
    if type(batch_limit) is not int or batch_limit < 1:
        raise ValueError("batch_limit must be a positive integer")
    if type(context_limit) is not int or context_limit < 1:
        raise ValueError("context_limit must be a positive integer")
    with session._tree_lock:
        state = session.task_control.get("orchestration") or {}
        pending = [e for e in state.get("events", []) if e["state"] == "pending"]
        if not pending:
            return []
        prev_msgs, prev_tree = session.messages, session.tree
        session.messages, session.tree = copy.deepcopy(prev_msgs), copy.deepcopy(prev_tree)
        delivered = []
        try:
            with edit_control(session=session) as control:
                task = control.get("task") or {}
                work = {i["attempt_id"]: i for i in state["work"]}
                envs, remaining = state.get("environments", {}), context_limit
                for event in pending:
                    if (event["task_id"], event["revision"]) != (task.get("id"), task.get("revision")):
                        event["state"] = "stale"
                        continue
                    if task.get("status") not in {"active", "waiting_user"}:
                        continue
                    item = work[event["attempt_id"]]
                    checkout = envs.get(item["work_id"], {}).get("worktree")
                    content = (
                        f"Worker result data for attempt {event['attempt_id']}, revision {event['revision']}: {event['kind']}.\n"
                        + (f"Managed checkout: {checkout}\n" if checkout else "")
                        + f"{item.get('summary', '')}"
                    )
                    if len(delivered) == batch_limit or remaining < len(content):
                        break
                    msg_id = f"orchestration:{event['event_id']}"
                    session.messages.append(
                        {
                            "role": "user",
                            "internal": True,
                            "source": {"kind": "orchestration-event", "id": msg_id, "trace_id": item["trace_id"]},
                            "content": content,
                        }
                    )
                    event.update(state="delivered", message_id=msg_id)
                    delivered.append(msg_id)
                    remaining -= len(content)
        except BaseException:
            session.messages, session.tree = prev_msgs, prev_tree
            raise
        return delivered
