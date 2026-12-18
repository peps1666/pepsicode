"""Completion evidence for tasks that request Worker reports as the result."""

import re

_REPORT_ONLY = re.compile(
    r"(?:只|仅)(?:想)?体验(?:异步)?派工|(?:只|仅)(?:需|要)?(?:汇报|报告)\s*(?:各|每个|两个|派工|worker)"
    r"|\b(?:just|only) (?:report|summarize) (?:the )?worker\b",
    re.I,
)
_DELIVER = re.compile(
    r"(?:请|改为|现在要|还要|(?<!不)需要|务必)\s*(?:正式交付|合并|集成|提交\s*PR)|\b(?:please|now) (?:deliver|integrate|merge|open a PR)\b",
    re.I,
)


def _requires_project(task):
    req = task.get("requirements") or {}
    return any(req.get(k) for k in ("delivery_target", "artifacts", "behavior")) or any(
        s.get("source") == "caller" for s in task.get("criterion_sources", {}).values()
    )


def bind_worker_output(task, kind):
    output = task.get("orchestration_output") or {}
    if kind == "worker_reports" and _requires_project(task):
        raise ValueError("The parent task requires project delivery")
    if kind and output.get("revision") == task["revision"] and output["kind"] != kind:
        raise ValueError("The current assignments already have a different deliverable")
    if output.get("revision") != task["revision"]:
        task["orchestration_output"] = {"revision": task["revision"], "kind": kind or "project"}


def worker_report_only(task):
    output = task.get("orchestration_output") or {}
    return (
        output.get("kind") == "worker_reports"
        and output.get("revision") == task.get("revision")
        and not _requires_project(task)
    )


def restore_worker_output(control):
    task = control.get("task") or {}
    if "orchestration_output" in task or not worker_results(control, task):
        return
    for text in reversed([task.get("objective", ""), *task.get("instructions", [])]):
        if _REPORT_ONLY.search(text):
            task["orchestration_output"] = {"revision": task["revision"], "kind": "worker_reports"}
            break
        if _DELIVER.search(text):
            break


def worker_results(control, task):
    state = control.get("orchestration") or {}
    latest = {
        i["work_id"]: i
        for i in state.get("work", [])
        if (i["task_id"], i["revision"]) == (task["id"], task["revision"])
    }
    envs = state.get("environments") or {}
    return [
        {
            **{k: i[k] for k in ("work_id", "attempt_id", "trace_id", "work_key", "state")},
            "worktree": envs.get(wid, {}).get("worktree"),
        }
        for wid, i in latest.items()
    ]
