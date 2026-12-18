"""Session-owned task state. Persistence precedes acknowledgements and effects."""

from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from contextlib import contextmanager

from pepsicode.core.file_contract import artifact_requirements, file_mentions
from pepsicode.core.session_tree import current_session
from pepsicode.execution.runtime import current_scope

_fallback_lock = threading.RLock()
_TASK_STATUSES = {
    "active",
    "answered",
    "complete",
    "incomplete",
    "waiting_user",
    "cancelled",
    "blocked",
    "unknown",
    "budget_exhausted",
}
_HISTORICAL_FIELDS = {
    "evidence",
    "acceptance_changes",
    "request_sources",
    "classification_history",
    "acceptance_history",
}


def owner(context=None):
    scope = (getattr(context, "execution", None) if context else None) or current_scope()
    if scope and scope.parent_task_id is not None:
        return None, scope.control
    if (session := current_session()) is not None:
        return session, session.task_control
    if scope and (scope.budget or scope.journal or scope.control):
        return None, scope.control
    if context is not None:
        return None, context.control
    return (None, scope.control) if scope else (None, {})


def validate_control(control):
    if not isinstance(control, dict) or isinstance(control.get("version", 1), bool) or control.get("version", 1) != 1:
        raise ValueError("Unsupported task control state")
    if "orchestration" in control:
        from pepsicode.orchestration.schema import validate_orchestration

        validate_orchestration(control["orchestration"])
    if (task := control.get("task")) is not None:
        if not isinstance(task, dict) or not all(isinstance(task.get(k), str) and task[k] for k in ("id", "objective")):
            raise ValueError("Invalid persisted task identity")
        if isinstance(task.get("revision"), bool) or not isinstance(task.get("revision"), int) or task["revision"] < 1:
            raise ValueError("Invalid persisted task revision")
        if task.get("kind") not in {"answer", "change", "operation"} or task.get("status") not in _TASK_STATUSES:
            raise ValueError("Invalid persisted task phase")
        if not all(isinstance(task.get(k), list) for k in ("inputs", "instructions", "criteria", "evidence")):
            raise ValueError("Invalid persisted task collections")
        if not all(isinstance(v, str) for k in ("inputs", "instructions") for v in task[k]):
            raise ValueError("Invalid persisted task input")
        if "orchestration_output" in task:
            out = task["orchestration_output"]
            if (
                not isinstance(out, dict)
                or out.get("kind") not in ("project", "worker_reports")
                or type(out.get("revision")) is not int
                or not 1 <= out["revision"] <= task["revision"]
            ):
                raise ValueError("Invalid persisted orchestration deliverable")
        from pepsicode.core.task_acceptance import validate_criteria

        validate_criteria(task["criteria"])
    inbox = control.get("inbox", {})
    if not isinstance(inbox, dict) or not all(
        isinstance(inbox.get(k, []), list) for k in ("pending", "claimed", "returned")
    ):
        raise ValueError("Invalid persisted inbox")
    from pepsicode.core.input_queue import QueuedInput

    for k in ("pending", "claimed", "returned"):
        for item in inbox.get(k, []):
            QueuedInput(**item)
    if not isinstance(control.get("todos", []), list) or not isinstance(control.get("questions", []), list):
        raise ValueError("Invalid persisted task metadata")
    for item in control.get("todos", []):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("content"), str)
            or item.get("status") not in {"pending", "in_progress", "completed"}
        ):
            raise ValueError("Invalid persisted todo")
    for item in control.get("questions", []):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("question"), str)
            or item.get("status") not in {"pending", "answered"}
            or not isinstance(item.get("required"), bool)
        ):
            raise ValueError("Invalid persisted question")


@contextmanager
def edit_control(context=None, session=None):
    from pepsicode.core.session import save_session

    session, control = owner(context) if session is None else (session, session.task_control)
    with session._tree_lock if session else _fallback_lock:
        before = copy.deepcopy(control)
        try:
            yield control
            control.setdefault("version", 1)
            if session:
                if session.agent_traces.has_records() or before.get("orchestration") != control.get("orchestration"):
                    session.agent_traces.touch()
                save_session(session)
        except BaseException:
            control.clear()
            control.update(before)
            raise


def snapshot(context=None):
    session, control = owner(context)
    with session._tree_lock if session else _fallback_lock:
        return copy.deepcopy(control)


def task_peek(context=None):
    session, control = owner(context)
    with session._tree_lock if session else _fallback_lock:
        if not (task := control.get("task")):
            return None
        return {
            "id": task.get("id"),
            "revision": task.get("revision"),
            "kind": task.get("kind"),
            "read_only_request": bool((task.get("classification") or {}).get("read_only_request")),
        }


def pending_questions(control, task_id):
    from pepsicode.core.session_tree import branch_path

    pending = [q for q in control.get("questions", []) if q["task_id"] == task_id and q["status"] == "pending"]
    if (session := current_session()) is None or not any(q.get("trace_id") for q in pending):
        return pending
    with session._tree_lock:
        ancestors = {n["id"] for n in branch_path(session)}
        traces = {n.trace_id: n for n in session.agent_traces.all_nodes()}
    return [
        q
        for q in pending
        if q.get("trace_id") not in traces
        or not traces[q["trace_id"]].branch_entry_id
        or traces[q["trace_id"]].branch_entry_id in ancestors
    ]


def classify_intent(text):
    only = bool(
        re.search(
            r"只(?:需|要)?(?:解释|分析|审查|给方案|提建议|讨论)|仅(?:解释|分析|讨论)|"
            r"不要(?:改|写)(?:动)?(?:任何)?(?:代码|文件)|别(?:改|动)(?:代码|文件)?|"
            r"先(?:不要|别)(?:改|动|写)|暂不(?:修改|改动|实现)|"
            r"先(?:给|出|提)(?:个|一个|份)?(?:方案|计划|建议|思路)|"
            r"(?:只|先)看(?:一下)?(?:方案|思路)|"
            r"do not (?:edit|modify)(?: any)? (?:files|code)|explain only|"
            r"only (?:explain|analy[sz]e|discuss)|stop (?:editing|modifying)|"
            r"(?:give|propose) (?:me )?a plan first|plan only",
            text,
            re.I,
        )
    )
    mixed = bool(
        re.search(
            r"(?:再|并|然后|接着).*(?:改|实现|做|添加|修复|运行|执行)|\b(?:and|then)\s+(?:fix|implement|change|create|run)",
            text,
            re.I,
        )
    )
    norm = re.sub(r"^(?:请你|请|帮我|帮忙|麻烦你)[，,\s]*", "", text.strip())
    subj, pred = (
        r"(?:这个|当前|本)?项目(?:里|里面|中)?",
        r"(?:(?:有啥|有什么|都有啥|都有什么|有哪些)(?:文件|内容|东西|功能|模块)?|是什么|是做什么的)",
    )
    overview = bool(
        re.fullmatch(
            rf"(?:(?:看看?|看一下|了解(?:一下)?|介绍(?:一下)?|说说|告诉我)\s*{subj}(?:{pred})?|{subj}{pred})[？?。！!\s]*",
            norm,
        )
    )
    only = (only and not mixed) or overview
    question = bool(
        re.search(
            r"^(?:如何|怎么|为什么|解释|分析|审查|对比|聊聊?|讨论|请问|说说|what\b|why\b|how\b|explain\b|review\b|compare\b)"
            r"|(?:是什么|是什么意思|有什么区别|怎么画|怎么回事|怎么办)[？?。\s]*$",
            norm,
            re.I,
        )
    )
    action = bool(
        re.search(
            r"实现|修复|修改|改一下|改一改|添加|新增|支持|创建|生成|编写|写(?:一个|个|一份)|^画|画(?:一个|个|一幅|幅|一张|张|一下)|换成|替换|改为|改成|移除|重构|优化|补充|部署|执行|运行|完成|请把|做成|删除|迁移|重命名|\b(?:implement|fix|create|add|build|update|change|modify|edit|remove|delete|rename|migrate|deploy|execute|run|support)\b",
            text,
            re.I,
        )
    )
    kind = "answer" if only or (question and not mixed) else "change" if action or mixed else "answer"
    explicit = bool(
        re.search(
            r"^(?:实现|修复|修改|添加|新增|支持|做成|删除|移除|迁移|重命名|把|implement\b|fix\b|create\b|add\b|support\b|modify\b|edit\b|remove\b|delete\b|rename\b|migrate\b)|请把|\bcan you\s+(?:fix|implement|create)",
            norm,
            re.I,
        )
    )
    return {
        "kind": kind,
        "source": "rule",
        "locked": only or (kind == "change" and (explicit or mixed)),
        "read_only_request": only,
        **({"project_overview": True} if overview else {}),
    }


def infer_kind(text):
    return classify_intent(text)["kind"]


def is_continuation(text):
    return bool(
        re.fullmatch(r"\s*(?:继续|继续执行|接着做|continue|resume)[.!。！\s]*", text, re.I)
        or re.match(r"\s*继续(?:处理|完成|执行|推进)(?:当前|这个|之前)任务", text)
    )


def begin_task(messages, runtime):
    if (
        human := next((m for m in reversed(messages) if m.get("role") == "user" and not m.get("internal")), None)
    ) is None:
        return None
    source = human.setdefault("source", {"kind": "human", "id": uuid.uuid4().hex})
    input_id = source.setdefault("id", uuid.uuid4().hex)
    with edit_control() as control:
        task = control.get("task")
        if task and input_id in task["inputs"]:
            task.update(status="active", evidence=[])
            if not task.get("pending_intents"):
                task["admitted_revision"] = task["revision"]
            return copy.deepcopy(task)
        answer_to = source.get("answerTo", [])
        pending = pending_questions(control, task["id"]) if task else []
        if answer_to and not set(answer_to) <= {q["id"] for q in pending}:
            raise ValueError("Question is no longer pending in the current task")
        orch = control.get("orchestration") or {}
        if (
            task
            and runtime.get("orchestration", {}).get("enabled")
            and task["id"] in orch.get("budgets", {})
            and task["status"] not in {"complete", "answered", "cancelled"}
            and not answer_to
            and source.get("mode") != "follow_up"
            and re.fullmatch(r"\s*(?:继续|继续执行|接着做|continue|resume)[.!。！\s]*", human["content"], re.I)
            and any(
                i["task_id"] == task["id"]
                and i["revision"] == task["revision"]
                and i["state"] in {"queued", "starting", "stop_requested", "recovery_pending", "waiting_user"}
                for i in orch.get("work", [])
            )
        ):
            task.update(status="active", evidence=[])
            return copy.deepcopy(task)
        resume = (
            task
            and source.get("mode") != "follow_up"
            and (
                answer_to
                or (
                    (task["status"] == "waiting_user" or is_continuation(human["content"]))
                    and task["status"] not in {"complete", "answered"}
                )
            )
        )
        if resume:
            from pepsicode.core.task_intent import apply_user_instruction

            waiting = task["status"] == "waiting_user"
            apply_user_instruction(task, input_id, human["content"], delivered=True)
            for q in pending:
                if q["id"] in answer_to or (
                    len(pending) == 1 and not answer_to and (not q.get("trace_id") or (waiting and q["required"]))
                ):
                    q.update(status="answered", answer=human["content"], answer_input_id=input_id)
        else:
            if task:
                control.setdefault("task_history", []).append(copy.deepcopy(task))
            kind = runtime.get("taskKind") or infer_kind(human["content"])
            if kind not in {"answer", "change", "operation"}:
                raise ValueError("taskKind must be answer, change, or operation")
            task = {
                "id": uuid.uuid4().hex,
                "revision": 1,
                "objective": human["content"],
                "kind": kind,
                "status": "active",
                "inputs": [input_id],
                "instructions": [],
                "criteria": [],
                "criteria_revision": 0,
                "evidence": [],
                "classification": {
                    **classify_intent(human["content"]),
                    **({"kind": kind, "source": "caller", "locked": True} if runtime.get("taskKind") else {}),
                },
                "required_artifacts": artifact_requirements(human["content"]) if kind != "answer" else [],
                "file_mentions": file_mentions(human["content"], input_id),
                "file_contract_version": 2,
                "request_sources": [{"id": input_id, "text": human["content"], "source": "human"}],
            }
            control["task"] = task
            if len(arts := task["required_artifacts"]) == 1 and re.search(
                r"\.(?:md|txt|png|svg|pdf|docx|csv)$", arts[0]["path"], re.I
            ):
                task["criteria"] = [{"id": "requested-artifact", "kind": "file_exists", "path": arts[0]["path"]}]
                task["criteria_revision"] = task["revision"]
                task["criterion_sources"] = {
                    "requested-artifact": {
                        "source": "inferred",
                        "input_id": input_id,
                        "purpose": "Check the requested artifact exists",
                    }
                }
        if not task.get("pending_intents"):
            task["admitted_revision"] = task["revision"]
        return copy.deepcopy(task)


def admit_steering(items, *, messages=None):
    from pepsicode.core.task_intent import apply_user_instruction

    session, _ = owner()
    with session._tree_lock if session else _fallback_lock:
        tree, saved_msgs = (copy.deepcopy(session.tree), list(session.messages)) if session else (None, None)
        try:
            with edit_control() as control:
                if task := control.get("task"):
                    for item in items:
                        if item.mode == "steer" and not item.external:
                            apply_user_instruction(task, item.id, item.content, delivered=True)
                            if item.answer_to:
                                for q in pending_questions(control, task["id"]):
                                    if q["id"] in item.answer_to:
                                        q.update(status="answered", answer=item.content, answer_input_id=item.id)
                if messages is not None:
                    from pepsicode.core.session_tree import checkpoint_messages

                    checkpoint_messages(messages)
        except BaseException:
            if session:
                session.tree, session.messages = tree, saved_msgs
            raise
    if (scope := current_scope()) and scope.permissions and hasattr(scope.permissions, "clear_task_grants"):
        scope.permissions.clear_task_grants()


def task_context():
    if not (task := snapshot().get("task")):
        return None
    view = {k: v for k, v in task.items() if k not in _HISTORICAL_FIELDS}
    view["evidence"] = [{k: v for k, v in i.items() if k not in {"output", "argv"}} for i in task["evidence"]]
    encoded = json.dumps(view, ensure_ascii=False)
    scope = current_scope()
    if scope and scope.parent_task_id is not None:
        text = f"Parent task projection (read-only): {encoded}\nDo not change the parent task or treat your report as acceptance evidence."
    else:
        from pepsicode.orchestration.reporting import worker_report_only

        if worker_report_only(task):
            guidance = "\nThe deliverable is a summary of the current Workers' reports. The host checks collection, revision and pending questions. Summarize what the Workers actually reported."
        elif task.get("kind") == "answer" and not task.get("criteria") and not task.get("required_artifacts"):
            guidance = "\nAnswer directly using read-only investigation as needed; do not run tests or call task_state classify unless reclassification is genuinely needed."
        else:
            last_id = task["inputs"][-1] if task.get("inputs") else ""
            guidance = (
                f"\n(Use exact task_id={task['id']!r}, revision={task['revision']}, last_input_id={last_id!r} if calling task_state.)\n"
                "If the user is only asking, discussing, or seeking advice/ideas (even when mentioning coding terms), "
                "answer directly without editing files, running tests, or calling task_state. "
                "For actual development changes, implement and verify appropriately (adaptive: run targeted tests for code "
                "changes; keep doc/text-only edits lightweight). When explicit acceptance conditions are needed or "
                "requested, use task_state define (file_exists/file_contains/command with workspace-relative paths and "
                "argv arrays). Do not overwrite an existing criterion id with define; use a new id or revise with the "
                "latest human instruction_id after a requirement change. Required unanswered questions block completion."
            )
        text = f"Current task contract: {encoded}{guidance}"
    return {"role": "system", "internal": True, "source": {"kind": "task-policy"}, "content": text}
