"""Turn execution and service-mode turn notifications for PepsiCodeServer."""

from __future__ import annotations

import asyncio
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

from pepsicode.cli.cli_commands import expand_prompt_command
from pepsicode.core.agent_loop import run_agent_turn_stream
from pepsicode.core.session_tree import format_tree, record_messages, recording_session
from pepsicode.core.verification import run_verified_turn
from pepsicode.logging_config import get_logger
from pepsicode.runtime_bootstrap import BRANCH_METHODS, parse_branch_command, regenerate_session
from pepsicode.server import protocol
from pepsicode.server.session_runtime import ClientSession, app_attr
from pepsicode.server.thinking import ThinkingStream
from pepsicode.service.policy import check_policy_checkpoint
from pepsicode.types import ChatMessage
from pepsicode.usage import usage_snapshot

logger = get_logger("server")


def record_service_turn_notifications(server: Any, session: ClientSession, task: dict[str, Any] | None) -> None:
    host = server.service_host
    if host is None or session.session_data is None:
        return
    sid, control = session.session_data.session_id, session.session_data.task_control or {}
    questions = [
        q for q in control.get("questions", []) if isinstance(q, dict) and q.get("status") != "answered" and q.get("id")
    ]
    for q in questions:
        host.notify(
            dedup_key=f"question:{sid}:{q['id']}",
            title=f"Question awaiting reply ({q['id']})",
            body=str(q.get("question", ""))[:300],
        )
    orch = control.get("orchestration") or {}
    deliveries = [d for d in (orch.get("deliveries") or {}).values() if isinstance(d, dict)]
    delivered_info = ((task or {}).get("acceptance") or {}).get("delivered") or {}
    if (task and task.get("status") == "complete") or deliveries:
        task_id, rev = (task or {}).get("id", "task"), (task or {}).get("revision", 1)
        ver = (
            delivered_info.get("head_sha")
            or (deliveries[-1].get("head_sha") if deliveries else "")
            or (task or {}).get("status", "delivered")
        )
        pending = [f"question:{q['id']}" for q in questions] + [
            f"reconcile:{did}"
            for d in deliveries
            if d.get("status") == "uncertain" and (did := d.get("delivery_id", ""))
        ]
        retained = sum(
            1 for e in (orch.get("environments") or {}).values() if isinstance(e, dict) and e.get("state") != "pruned"
        )
        body = (
            f"status={(task or {}).get('status', 'delivered')}; version={str(ver)[:12]}; "
            f"evidence={len((task or {}).get('evidence') or [])}; pending_actions={','.join(pending) or 'none'}; "
            f"retained_environments={retained}"
        )
        host.notify(
            dedup_key=f"delivery:{sid}:{task_id}:r{rev}:{ver}",
            title=f"Task delivery summary ({task_id})",
            body=body[:500],
        )


async def run_turn_background(
    server: Any,
    req_id: int | str,
    params: dict[str, Any],
    session: ClientSession,
    emit: Any,
    websocket: Any,
    loop: asyncio.AbstractEventLoop,
) -> None:
    try:
        response = protocol.make_response(req_id, result=await run_turn(server, params, session, emit, loop))
    except Exception as error:  # noqa: BLE001
        logger.exception("Error in turn/run")
        session.input_queue.close()
        await emit(
            "turn/end",
            {
                "status": "error",
                "error": str(error),
                "task": session.session_data.task_control.get("task") if session.session_data else None,
            },
        )
        response = protocol.make_response(req_id, error=protocol.make_error(protocol.ERR_INTERNAL, str(error)))
    finally:
        session.input_queue.close()
    if websocket is not None:
        try:
            await websocket.send(json.dumps(response, ensure_ascii=False, default=str))
        except Exception as error:  # noqa: BLE001
            logger.warning("Failed to send turn/run response: %s", error)


def _prepare_turn_runtime(server: Any, params: dict[str, Any], session: ClientSession) -> dict[str, Any] | None:
    if params.get("task_kind") is not None and params["task_kind"] not in {"answer", "change", "operation"}:
        raise ValueError("task_kind must be answer, change, or operation")
    if params.get("acceptance") is not None:
        from pepsicode.core.task_acceptance import validate_criteria

        validate_criteria(params["acceptance"])
    if params.get("task_requirements") is not None:
        from pepsicode.core.task_acceptance import validate_requirements

        validate_requirements(params["task_requirements"])
    answer_to = params.get("answer_to", [])
    if not isinstance(answer_to, list) or not all(isinstance(i, str) and i for i in answer_to):
        raise ValueError("answer_to must be an array of question IDs")
    if session.model is None:
        raise RuntimeError("Session not initialized. Call session/create first.")
    runtime: dict[str, Any] | None = session.runtime
    if not params.get("_orchestration_client", True) and (runtime or {}).get("orchestration", {}).get("enabled"):
        orch = session.session_data.task_control.get("orchestration", {}) if session.session_data else {}
        if server.service_mode or any(r["state"] != "settled" for r in orch.get("effects", [])):
            raise ValueError("This client does not support asynchronous orchestration; update the client")
        base = dict(runtime or {})
        runtime = {**base, "orchestration": {**base["orchestration"], "enabled": False}}
    if (host := server.service_host) is not None:
        if not host.storage_ok():
            raise ValueError("Service event storage is failing; new work is paused until the operator clears the fault")
        policy, effective, reason = host.policy_effective()
        if not effective:
            raise PermissionError(f"Unattended policy is not effective: {reason}")
        runtime = dict(runtime or {})
        runtime["_servicePolicyCheckpoint"] = lambda **ctx: check_policy_checkpoint(host.load_policy(), **ctx)
        for setting, key in (
            ("modelRequestLimit", "max_requests"),
            ("budgetLimitUsd", "max_cost_usd"),
            ("taskTimeout", "max_duration_seconds"),
        ):
            if (cap := policy["limits"].get(key)) is not None:
                cfg = runtime.get(setting, 200 if setting == "modelRequestLimit" else None)
                runtime[setting] = cap if cfg is None else min(cap, cfg)
    return runtime


async def _prepare_turn_input(
    server: Any, params: dict[str, Any], session: ClientSession, emit: Any
) -> dict[str, Any] | None:
    answer_to, user_input = params.get("answer_to", []), params.get("input", "").strip()
    if not answer_to and user_input.partition(" ")[0] == "/answer":
        parts = user_input.split(maxsplit=2)
        if len(parts) != 3:
            raise ValueError("Usage: /answer <question-id> <reply>")
        answer_to, user_input = [parts[1]], parts[2]
    regen = not answer_to and ("regenerate_entry_id" in params or user_input == "/retry")
    regen_prompt = None
    if regen:
        session.snapshot()
        data = session.require_session_data()
        regen_prompt, user_input = regenerate_session(data, params.get("regenerate_entry_id"))
        session.messages = list(cast(list[ChatMessage], data.messages))
        if session.context_manager:
            session.context_manager.select_branch(
                cast(list[dict[str, Any]], session.messages), session.cwd, session.permissions
            )
    if not user_input:
        raise ValueError("Missing 'input' parameter")
    if not answer_to and not regen and user_input.split()[0] in BRANCH_METHODS:
        cmd, entry_id = parse_branch_command(user_input)
        if entry_id is None and cmd != "/clone":
            session.snapshot()
            out = format_tree(session.require_session_data(), users_only=cmd == "/fork")
            await emit("message/start", {})
            await emit("message/end", {"content": out})
            await emit("turn/end", {"status": "ok"})
            return {"output": out}
        res: dict[str, Any] = await server._change_branch(BRANCH_METHODS[cmd], {"entry_id": entry_id}, session, emit)
        await emit("turn/end", {"status": "ok"})
        return res
    prompt_msg = None if answer_to else regen_prompt or expand_prompt_command(user_input, session.cwd)
    if user_input.startswith("/") and prompt_msg is None and not answer_to:
        cmd_res: dict[str, Any] = await server._handle_local_command(user_input, session, emit)
        content = cmd_res.get("output")
        if cmd_res.get("status") == "unknown_command":
            content = f"Unknown command: {user_input.split()[0]}. Use /help or /commands."
        elif cmd_res.get("status") == "plan_mode":
            content = f"Plan mode active. Plan file: {cmd_res['plan_file']}"
        if content:
            await emit("message/start", {})
            await emit("message/end", {"content": content, "is_error": cmd_res.get("status") == "unknown_command"})
        await emit("turn/end", {"status": "ok"})
        return cmd_res
    if answer_to:
        from pepsicode.core.task_control import pending_questions

        data = session.require_session_data()
        with recording_session(data):
            ctrl = data.task_control
            if not set(answer_to) <= {q["id"] for q in pending_questions(ctrl, (ctrl.get("task") or {}).get("id"))}:
                raise ValueError("Question is no longer pending in the current task")
    session.messages.append(cast(ChatMessage, prompt_msg or {"role": "user", "content": user_input}))
    if answer_to:
        cast(dict[str, Any], session.messages[-1]).setdefault("source", {"kind": "human", "id": uuid.uuid4().hex})[
            "answerTo"
        ] = answer_to
    if session.session_data is not None:
        record_messages(session.session_data, cast(list[dict[str, Any]], session.messages))
    if regen:
        if session.runtime is not None:
            session.runtime.pop("_lastVerification", None)
        await emit("session/view", session.conversation_view())
    return None


def _build_stream_callbacks(
    session: ClientSession, emit: Any, loop: asyncio.AbstractEventLoop
) -> tuple[ThinkingStream, dict[str, Any]]:
    message_started = False

    def send(name: str, data: dict[str, Any]) -> None:
        asyncio.run_coroutine_threadsafe(emit(name, data), loop)

    thinking = ThinkingStream(send)

    def on_token(token: Any) -> None:
        nonlocal message_started
        thinking.consume(token)
        if token.type == "usage":
            send("usage/update", usage_snapshot(session.context_manager, token.usage))
        elif token.type == "text":
            if not message_started:
                message_started = True
                send("message/start", {})
            send("message/delta", {"text": token.content})

    def on_tool_event(event_name: str, data: dict[str, Any]) -> None:
        thinking.finish()
        if isinstance(data.get("output"), str):
            data = {**data, "output": data["output"][:10000]}
        send(event_name, data)

    def finish_msg(content: str, *, is_error: bool) -> None:
        nonlocal message_started
        thinking.finish("interrupted" if is_error else "completed")
        if not message_started:
            send("message/start", {})
        send("message/end", {"content": content, "is_error": is_error})
        message_started = False

    def on_progress(content: str) -> None:
        nonlocal message_started
        thinking.finish("cancelled" if session._cancellation_event.is_set() else "completed")
        if message_started:
            send("message/end", {"content": content, "role": "progress"})
            message_started = False
        else:
            send("progress/message", {"content": content})

    def on_usage(usage: dict[str, Any]) -> None:
        send("cost/update", session.cost_snapshot())
        send("usage/update", usage_snapshot(session.context_manager, usage))

    return thinking, {
        "on_token": on_token,
        "on_tool_event": on_tool_event,
        "on_tool_start": lambda name, inp: send("tool/call", {"tool": name, "input": inp, "status": "running"}),
        "on_tool_result": lambda name, out, err: send(
            "tool/result", {"tool": name, "output": out[:5000], "is_error": err, "status": "done"}
        ),
        "on_assistant_message": lambda c: finish_msg(c, is_error=False),
        "on_error_message": lambda c: finish_msg(c, is_error=True),
        "on_progress_message": on_progress,
        "on_usage": on_usage,
    }


async def _finalize_turn(server: Any, session: ClientSession, emit: Any) -> dict[str, Any]:
    if session.session_data is not None:
        try:
            session.snapshot(record_tree=False)
            await emit("session/saved", {"session_id": session.session_data.session_id})
        except Exception as error:  # noqa: BLE001
            logger.warning("Failed to save session: %s", error)
        await emit("session/view", session.conversation_view())
    execution = (
        (session.runtime or {}).get("_lastExecution")
        or (session.session_data.execution_state if session.session_data else None)
        or {}
    )
    status = execution.get("state", "cancelled" if session._cancellation_event.is_set() else "completed")
    status = "completed" if status == "succeeded" else status
    task = session.session_data.task_control.get("task") if session.session_data else None
    if task and task["status"] not in {"complete", "answered", "active"}:
        status = task["status"]
    if server.service_host is not None and session.session_data is not None:
        server._record_service_turn_notifications(session, task)
    await emit(
        "turn/end",
        {
            "status": status,
            "execution": execution,
            "task": task,
            "messages": len(session.messages),
            "verification": (session.runtime or {}).get("_lastVerification"),
        },
    )
    last_asst = next((m for m in reversed(session.messages) if m.get("role") == "assistant"), None)
    return {
        "status": status,
        "messages": len(session.messages),
        "last_message": last_asst.get("content", "") if last_asst else "",
    }


async def run_turn(
    server: Any, params: dict[str, Any], session: ClientSession, emit: Any, loop: asyncio.AbstractEventLoop
) -> dict[str, Any]:
    runtime, host, perms = (
        _prepare_turn_runtime(server, params, session),
        server.service_host,
        session.require_permissions(),
    )
    async with session._turn_lock:
        if session._closing:
            raise ValueError("Connection is closing")
        if session._cancellation_event.is_set():
            await emit("turn/end", {"status": "cancelled"})
            return {"status": "cancelled", "messages": len(session.messages)}
        if session._worker_active.is_set():
            raise ValueError("The previous turn is still finishing")
        if (result := await _prepare_turn_input(server, params, session, emit)) is not None:
            return result
        if not session.input_queue.accepting:
            if session.session_data is not None:
                session.input_queue.bind_session(session.session_data)
            session.input_queue.start(lambda u: asyncio.run_coroutine_threadsafe(emit("input/queue", u), loop))
        if host is not None and session.session_data is not None:
            host.flush_pending_external(session.session_data.session_id)
        perms.begin_turn()
        session._rebuild_system_prompt()
        if session.context_manager is not None:
            session.context_manager.messages = list(cast(list[dict[str, Any]], session.messages))
        await emit("usage/update", usage_snapshot(session.context_manager, None))

        thinking, callbacks = _build_stream_callbacks(session, emit, loop)
        runner = app_attr("run_agent_turn_stream", run_agent_turn_stream)
        verified_runner = app_attr("run_verified_turn", run_verified_turn)

        def run_turn_sync() -> list[ChatMessage]:
            try:
                with recording_session(session.session_data):
                    return cast(
                        list[ChatMessage],
                        verified_runner(
                            runtime=runtime,
                            task_kind=params.get("task_kind"),
                            acceptance=params.get("acceptance"),
                            task_requirements=params.get("task_requirements"),
                            runner=runner,
                            input_queue=session.input_queue,
                            cancellation_event=session._cancellation_event,
                            on_verification=lambda r: asyncio.run_coroutine_threadsafe(
                                emit("verification/update", r), loop
                            ),
                            model=session.model,
                            tools=session.tools,
                            messages=list(session.messages),
                            cwd=session.cwd,
                            permissions=perms,
                            context_manager=session.context_manager,
                            cost_tracker=session.cost_tracker,
                            hook_engine=session.hook_engine,
                            memory=session.memory_manager,
                            **callbacks,
                        ),
                    )
            finally:
                thinking.finish("cancelled" if session._cancellation_event.is_set() else "interrupted")
                session._worker_active.clear()

        executor = ThreadPoolExecutor(max_workers=1)
        session._worker_active.set()
        try:
            future = loop.run_in_executor(executor, run_turn_sync)
        except Exception:
            session._worker_active.clear()
            executor.shutdown(wait=False)
            raise
        session._current_turn_task = asyncio.wrap_future(future)
        try:
            session.messages = await session._current_turn_task
            if runtime is not session.runtime and session.runtime is not None and runtime is not None:
                for key in ("_lastExecution", "_lastVerification"):
                    if key in runtime:
                        session.runtime[key] = runtime[key]
                    else:
                        session.runtime.pop(key, None)
        except asyncio.CancelledError:
            await emit("turn/end", {"status": "cancelled"})
            return {"status": "cancelled", "messages": len(session.messages)}
        finally:
            perms.end_turn()
            executor.shutdown(wait=False)
        return await _finalize_turn(server, session, emit)
