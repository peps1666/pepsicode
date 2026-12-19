from __future__ import annotations

from typing import Any, Literal

from pepsicode.llm.assistant_text import parse_assistant_text

RequestMethod = Literal[
    "connection/auth",
    "session/create",
    "session/list",
    "session/resume",
    "session/delete",
    "session/tree",
    "agent/snapshot",
    "agent/cancel",
    "session/checkout",
    "session/detach",
    "session/events",
    "session/fork",
    "session/clone",
    "turn/regenerate",
    "turn/run",
    "turn/cancel",
    "turn/enqueue",
    "turn/dequeue",
    "tool/approve",
    "hooks/list",
    "hooks/reload",
    "permissions/set",
    "permissions/set_workspace_default",
    "plan/enter",
    "plan/exit",
    "plan/approve",
    "cost/query",
    "context/query",
    "tools/list",
    "commands/list",
    "config/validate",
    "model/settings",
    "model/update",
    "provider/probe",
    "provider/save",
    "provider/cancel",
    "service/health",
    "service/status",
    "service/rotate_token",
    "service/shutdown",
    "notifications/fetch",
    "status",
]

ERR_PARSE_ERROR, ERR_INVALID_REQUEST, ERR_METHOD_NOT_FOUND, ERR_INVALID_PARAMS, ERR_INTERNAL = (
    -32700,
    -32600,
    -32601,
    -32602,
    -32603,
)
ERR_PERMISSION, ERR_NOT_READY = -32000, -32001


def make_response(req_id: int | str, result: Any = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "response", "id": req_id, **({"error": error} if error is not None else {"result": result})}


def make_event(name: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": "event", "event": name, "data": data or {}}


def make_error(code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"code": code, "message": message, **({"data": data} if data is not None else {})}


def serialize_session_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("internal") or (role := msg.get("role")) == "system":
            continue
        if role == "assistant_thinking":
            raw_meta = msg.get("thinkingMeta")
            meta_list = raw_meta if isinstance(raw_meta, list) else []
            for idx, b in enumerate(msg.get("blocks", [])):
                if (
                    isinstance(b, dict)
                    and b.get("type") == "thinking"
                    and isinstance(c := b.get("thinking"), str)
                    and c.strip()
                ):
                    meta = meta_list[idx] if idx < len(meta_list) and isinstance(meta_list[idx], dict) else {}
                    history.append(
                        {
                            "role": "thinking",
                            "content": c,
                            **{
                                w: meta[k]
                                for k, w in (
                                    ("startedAt", "started_at"),
                                    ("durationMs", "duration_ms"),
                                    ("estimatedTokens", "estimated_tokens"),
                                )
                                if type(meta.get(k)) is int
                            },
                        }
                    )
        elif role in {"user", "assistant"}:
            content = str(
                msg.get("displayContent", msg.get("content", "")) if role == "user" else msg.get("content", "")
            )
            if role == "assistant" and not msg.get("isError"):
                content, _ = parse_assistant_text(content)
            history.append(
                {
                    "role": role,
                    "content": content,
                    "is_error": bool(msg.get("isError", False)),
                    "entry_id": msg.get("entryId"),
                    **{k: msg[k] for k in ("task", "verification") if isinstance(msg.get(k), dict)},
                }
            )
        elif role == "assistant_progress":
            content, _ = parse_assistant_text(str(msg.get("content", "")))
            history.append(
                {
                    "role": "progress",
                    "content": content,
                    **(
                        {"activity_kind": msg["activityKind"], "retry": msg.get("retry")}
                        if msg.get("activityKind")
                        else {}
                    ),
                }
            )
        elif role == "assistant_tool_call":
            history.append(
                {
                    "role": "tool_call",
                    "tool_name": str(msg.get("toolName", "unknown")),
                    "tool_input": msg.get("input"),
                    **({"call_id": msg["toolUseId"]} if msg.get("toolUseId") else {}),
                }
            )
        elif role == "tool_result":
            history.append(
                {
                    "role": "tool_result",
                    "content": str(msg.get("content", "")),
                    "tool_name": str(msg.get("toolName", "unknown")),
                    "is_error": bool(msg.get("isError", False)),
                    **{
                        w: msg[k]
                        for k, w in (
                            ("toolUseId", "call_id"),
                            ("startedAt", "started_at"),
                            ("durationMs", "duration_ms"),
                            ("toolStatus", "status"),
                            ("exitCode", "exit_code"),
                        )
                        if msg.get(k) is not None
                    },
                }
            )
    return history
