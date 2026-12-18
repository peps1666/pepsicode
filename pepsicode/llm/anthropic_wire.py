"""Anthropic Messages request encoding and response normalization."""

from __future__ import annotations

import html
import json
import logging
import re
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from pepsicode.llm.model_settings import image_input_error, reasoning_request_fields, request_output_tokens
from pepsicode.llm.providers import auth_headers, messages_url
from pepsicode.types import ChatMessage

if TYPE_CHECKING:
    from pepsicode.tooling import ToolRegistry

_MAX_TOKENS_STEP_DOWN_TIERS = (32768, 16384, 8192, 4096)
_OVERFLOW_RE = re.compile(
    r"prompt (?:is )?too long|request (?:is )?too large|maximum context length|"
    r"context (?:length|window|limit).{0,80}(?:exceed|too (?:long|large))|"
    r"exceed.{0,80}(?:context (?:length|window|limit)|input token limit)|"
    r"input.{0,40}tokens?.{0,40}exceed|too many input tokens"
)
_LIMIT_PATTERNS = (
    r"(?:valid\s+range[^0-9]{0,30}\[\s*\d+\s*,\s*|between\s+\d+\s+and\s+)(\d+)",
    r"(?:<=|at\s+most|no\s+more\s+than|(?:not|cannot|can't)\s+(?:be\s+)?(?:greater|larger|more)\s+than|less\s+than\s+or\s+equal\s+to?)\s*(\d+)",
    r"(?:exceeds?(?:\s+the)?\s+(?:model'?s?\s+)?(?:maximum|max|limit)(?:\s+allowed)?(?:\s+of|\s+value|\s*:)?|maximum(?:\s+allowed)?(?:\s+output)?(?:\s+tokens?)?(?:\s+is|\s+of|\s*:)?)\s*\(?(\d+)\)?",
    r"\b(?:max_tokens|max_output_tokens|max_completion_tokens)\b[^0-9]{0,20}\d+\s*>\s*(\d+)",
)
_USAGE_MAP = (
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cache_read_input_tokens", "cache_read_tokens"),
    ("cache_creation_input_tokens", "cache_write_tokens"),
    ("cache_read_tokens", "cache_read_tokens"),
    ("cache_write_tokens", "cache_write_tokens"),
)


def _read_json_body(response) -> Any:
    text = response.read().decode("utf-8")
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"error": {"message": text.strip()}}


def _extract_error_message(data: Any, status: int) -> str:
    if isinstance(data, dict) and isinstance(err := data.get("error"), dict) and isinstance(err.get("message"), str):
        message = err["message"].strip()
        if re.search(r"<!doctype\s+html|<html\b", message, flags=re.IGNORECASE):
            m = re.search(r"<title[^>]*>(.*?)</title>", message, flags=re.IGNORECASE | re.DOTALL)
            title = " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split()) if m else ""
            return (
                f"Model provider request failed (HTTP {status}): {title or 'The provider returned an HTML error page'}"
            )
        return str(message[:997].rstrip() + "..." if len(message) > 1000 else message)
    return f"Model request failed: {status}"


def _is_context_overflow(data: Any, status: int) -> bool:
    if status == 413:
        return True
    if status != 400 or not isinstance(data, dict):
        return False
    if isinstance(err := data.get("error", {}), dict) and any(
        c in {"context_length_exceeded", "prompt_too_long", "request_too_large"}
        for c in (err.get("type"), err.get("code"))
        if isinstance(c, str)
    ):
        return True
    return bool(_OVERFLOW_RE.search(_extract_error_message(data, status).lower()))


def _max_tokens_limit_from_error(data: Any, status: int, requested: int) -> int | None:
    if status != 400 or requested <= 4096 or _is_context_overflow(data, status):
        return None
    msg = _extract_error_message(data, status).lower()
    if (
        not re.search(r"\b(?:max_tokens|max_output_tokens|max_completion_tokens)\b", msg)
        or re.search(
            r"budget_tokens|(?:must|should)\s+(?:be\s+)?(?:greater|larger|more)\s+than|must\s+exceed|at\s+least|positive\s+integer",
            msg,
        )
        or not re.search(
            r"exceed|too\s+(?:large|big|high)|maximum|at\s+most|no\s+more\s+than|"
            r"(?:not|cannot|can't)\s+(?:be\s+)?(?:greater|larger|more)\s+than|"
            r"less\s+than\s+or\s+equal|valid\s+range|between\s+\d+\s+and\s+\d+|<=|>\s*\d+",
            msg,
        )
    ):
        return None
    candidates = [
        int(m.group(1)) for p in _LIMIT_PATTERNS for m in re.finditer(p, msg) if 256 <= int(m.group(1)) < requested
    ]
    return max(candidates) if candidates else next((t for t in _MAX_TOKENS_STEP_DOWN_TIERS if t < requested), None)


def _normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    norm = {dst: max(0, int(usage[src] or 0)) for src, dst in _USAGE_MAP if src in usage}
    if "prompt_cache_hit_tokens" in usage:
        hit = max(0, int(usage["prompt_cache_hit_tokens"] or 0))
        total = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        norm["cache_read_tokens"] = hit
        norm["input_tokens"] = max(0, int(usage.get("prompt_cache_miss_tokens", total - hit) or 0))
    return norm


def _to_text_block(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _to_assistant_text(message: dict[str, Any]) -> str:
    return (
        f"<progress>\n{message['content']}\n</progress>"
        if message["role"] == "assistant_progress"
        else str(message["content"])
    )


def _push_anthropic_message(messages: list[dict[str, Any]], role: str, block: dict[str, Any]) -> None:
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].append(block)
    else:
        messages.append({"role": role, "content": [block]})


def _to_anthropic_messages(messages: list[ChatMessage]) -> tuple[str, list[dict[str, Any]]]:
    raw = cast(list[dict[str, Any]], messages)
    if sum(m.get("role") == "system" for m in raw) > 1:
        logging.getLogger("pepsicode.llm.anthropic_adapter").warning(
            "Multiple system messages will be merged, changing the provider prefix"
        )
    system = "\n\n".join(m["content"] for m in raw if m["role"] == "system")
    converted: list[dict[str, Any]] = []
    for m in raw:
        role = m["role"]
        if role == "system":
            continue
        if role == "user":
            _push_anthropic_message(converted, "user", _to_text_block(m["content"]))
            for img in m.get("images", []):
                _push_anthropic_message(
                    converted,
                    "user",
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": img["media_type"], "data": img["data"]},
                    },
                )
        elif role in {"assistant", "assistant_progress"}:
            _push_anthropic_message(converted, "assistant", _to_text_block(_to_assistant_text(m)))
        elif role == "assistant_thinking":
            for block in m.get("blocks", []):
                _push_anthropic_message(converted, "assistant", block)
        elif role == "assistant_tool_call":
            _push_anthropic_message(
                converted,
                "assistant",
                {"type": "tool_use", "id": m["toolUseId"], "name": m["toolName"], "input": m["input"]},
            )
        else:
            _push_anthropic_message(
                converted,
                "user",
                {
                    "type": "tool_result",
                    "tool_use_id": m["toolUseId"],
                    "content": m["content"],
                    "is_error": m["isError"],
                },
            )
    return system, converted


def build_request(
    runtime: dict[str, Any],
    tools: ToolRegistry,
    model: str,
    system_message: str,
    converted_messages: list[dict[str, Any]],
    fit_output_to_context: Callable[[dict, str], None],
    *,
    stream: bool = False,
) -> urllib.request.Request:
    if any(
        b.get("type") == "image" for m in converted_messages if isinstance(m["content"], list) for b in m["content"]
    ):
        if problem := image_input_error(runtime, model):
            raise ValueError(problem)
    body: dict[str, Any] = {
        "model": model,
        "system": system_message,
        "messages": converted_messages,
        **({"stream": True} if stream else {}),
        "tools": [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in tools.model_tools(converted_messages)
        ],
        "max_tokens": request_output_tokens(runtime, model),
        **reasoning_request_fields(runtime, model),
    }
    fit_output_to_context(body, model)
    if runtime.get("promptCaching") is True:
        body["cache_control"] = {"type": "ephemeral"}
    return messages_request(runtime, body, stream=stream)


def request_body(request: urllib.request.Request) -> dict[str, Any]:
    if isinstance(attached := getattr(request, "_pepsi_body", None), dict):
        return attached
    if isinstance(request.data, (bytes, bytearray, str)) and isinstance(parsed := json.loads(request.data), dict):
        return parsed
    return {}


def messages_request(runtime: dict[str, Any], body: dict[str, Any], *, stream: bool = False) -> urllib.request.Request:
    req = urllib.request.Request(
        url=messages_url(runtime),
        data=json.dumps(body).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            **({"accept": "text/event-stream"} if stream else {}),
            **auth_headers(runtime),
        },
        method="POST",
    )
    req._pepsi_body = body  # type: ignore[attr-defined]
    return req
