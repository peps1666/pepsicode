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


def _read_json_body(response) -> Any:
    text = response.read().decode("utf-8")
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"error": {"message": text.strip()}}


def _extract_error_message(data: Any, status: int) -> str:
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = error["message"].strip()
            if re.search(r"<!doctype\s+html|<html\b", message, flags=re.IGNORECASE):
                title_match = re.search(r"<title[^>]*>(.*?)</title>", message, flags=re.IGNORECASE | re.DOTALL)
                title = ""
                if title_match:
                    title = html.unescape(re.sub(r"<[^>]+>", "", title_match.group(1)))
                    title = " ".join(title.split())
                detail = title or "The provider returned an HTML error page"
                return f"Model provider request failed (HTTP {status}): {detail}"
            if len(message) > 1000:
                message = message[:997].rstrip() + "..."
            return str(message)
    return f"Model request failed: {status}"


def _is_context_overflow(data: Any, status: int) -> bool:
    """A 400 can also mean an invalid model, credentials, or request parameters."""
    if status == 413:
        return True
    if status != 400 or not isinstance(data, dict):
        return False
    error = data.get("error", {})
    if isinstance(error, dict):
        codes = (error.get("type"), error.get("code"))
        if any(
            code in {"context_length_exceeded", "prompt_too_long", "request_too_large"}
            for code in codes
            if isinstance(code, str)
        ):
            return True
    message = _extract_error_message(data, status).lower()
    return bool(
        re.search(
            r"prompt (?:is )?too long|request (?:is )?too large|maximum context length|"
            r"context (?:length|window|limit).{0,80}(?:exceed|too (?:long|large))|"
            r"exceed.{0,80}(?:context (?:length|window|limit)|input token limit)|"
            r"input.{0,40}tokens?.{0,40}exceed|too many input tokens",
            message,
        )
    )


_MAX_TOKENS_STEP_DOWN_TIERS = (32768, 16384, 8192, 4096)


def _max_tokens_limit_from_error(data: Any, status: int, requested: int) -> int | None:
    """Detect HTTP 400 max_tokens upper-bound rejections and return a lower budget."""
    if status != 400 or requested <= 4096 or _is_context_overflow(data, status):
        return None
    message = _extract_error_message(data, status).lower()
    if not re.search(r"\b(?:max_tokens|max_output_tokens|max_completion_tokens)\b", message):
        return None
    if re.search(
        r"budget_tokens|(?:must|should)\s+(?:be\s+)?(?:greater|larger|more)\s+than|"
        r"must\s+exceed|at\s+least|positive\s+integer",
        message,
    ):
        return None
    upper_bound_hint = re.search(
        r"exceed|too\s+(?:large|big|high)|maximum|at\s+most|no\s+more\s+than|"
        r"(?:not|cannot|can't)\s+(?:be\s+)?(?:greater|larger|more)\s+than|"
        r"less\s+than\s+or\s+equal|valid\s+range|between\s+\d+\s+and\s+\d+|<=|>\s*\d+",
        message,
    )
    if not upper_bound_hint:
        return None
    patterns = (
        r"(?:valid\s+range[^0-9]{0,30}\[\s*\d+\s*,\s*|between\s+\d+\s+and\s+)(\d+)",
        r"(?:<=|at\s+most|no\s+more\s+than|(?:not|cannot|can't)\s+(?:be\s+)?(?:greater|larger|more)\s+than|less\s+than\s+or\s+equal\s+to?)\s*(\d+)",
        r"(?:exceeds?(?:\s+the)?\s+(?:model'?s?\s+)?(?:maximum|max|limit)(?:\s+allowed)?(?:\s+of|\s+value|\s*:)?|maximum(?:\s+allowed)?(?:\s+output)?(?:\s+tokens?)?(?:\s+is|\s+of|\s*:)?)\s*\(?(\d+)\)?",
        r"\b(?:max_tokens|max_output_tokens|max_completion_tokens)\b[^0-9]{0,20}\d+\s*>\s*(\d+)",
    )
    candidates: list[int] = []
    for pattern in patterns:
        for match in re.finditer(pattern, message):
            value = int(match.group(1))
            if 256 <= value < requested:
                candidates.append(value)
    if candidates:
        return max(candidates)
    for tier in _MAX_TOKENS_STEP_DOWN_TIERS:
        if tier < requested:
            return tier
    return None


def _normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    normalized = {}
    for source, target in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_input_tokens", "cache_read_tokens"),
        ("cache_creation_input_tokens", "cache_write_tokens"),
        ("cache_read_tokens", "cache_read_tokens"),
        ("cache_write_tokens", "cache_write_tokens"),
    ):
        if source in usage:
            normalized[target] = max(0, int(usage[source] or 0))
    if "prompt_cache_hit_tokens" in usage:
        hit = max(0, int(usage["prompt_cache_hit_tokens"] or 0))
        total = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        normalized["cache_read_tokens"] = hit
        normalized["input_tokens"] = max(0, int(usage.get("prompt_cache_miss_tokens", total - hit) or 0))
    return normalized


def _to_text_block(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _to_assistant_text(message: dict[str, Any]) -> str:
    if message["role"] == "assistant_progress":
        return f"<progress>\n{message['content']}\n</progress>"
    return str(message["content"])


def _push_anthropic_message(messages: list[dict[str, Any]], role: str, block: dict[str, Any]) -> None:
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].append(block)
    else:
        messages.append({"role": role, "content": [block]})


def _to_anthropic_messages(messages: list[ChatMessage]) -> tuple[str, list[dict[str, Any]]]:
    # ChatMessage is a total=False TypedDict, so every key is optional to the
    # type checker. The role branching below guarantees the relevant keys exist,
    # so cast to dict[str, Any] for keyed access (same shape _to_assistant_text
    # already expects).
    raw_messages = cast(list[dict[str, Any]], messages)
    if sum(message.get("role") == "system" for message in raw_messages) > 1:
        logging.getLogger("pepsicode.llm.anthropic_adapter").warning(
            "Multiple system messages will be merged, changing the provider prefix"
        )
    system = "\n\n".join(message["content"] for message in raw_messages if message["role"] == "system")
    converted: list[dict[str, Any]] = []
    for message in raw_messages:
        role = message["role"]
        if role == "system":
            continue
        if role == "user":
            _push_anthropic_message(converted, "user", _to_text_block(message["content"]))
            for image in message.get("images", []):
                _push_anthropic_message(
                    converted,
                    "user",
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": image["media_type"], "data": image["data"]},
                    },
                )
            continue
        if role in {"assistant", "assistant_progress"}:
            _push_anthropic_message(converted, "assistant", _to_text_block(_to_assistant_text(message)))
            continue
        if role == "assistant_thinking":
            for block in message.get("blocks", []):
                _push_anthropic_message(converted, "assistant", block)
            continue
        if role == "assistant_tool_call":
            _push_anthropic_message(
                converted,
                "assistant",
                {
                    "type": "tool_use",
                    "id": message["toolUseId"],
                    "name": message["toolName"],
                    "input": message["input"],
                },
            )
            continue
        _push_anthropic_message(
            converted,
            "user",
            {
                "type": "tool_result",
                "tool_use_id": message["toolUseId"],
                "content": message["content"],
                "is_error": message["isError"],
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
        block.get("type") == "image"
        for message in converted_messages
        if isinstance(message["content"], list)
        for block in message["content"]
    ):
        problem = image_input_error(runtime, model)
        if problem:
            raise ValueError(problem)
    request_body: dict[str, Any] = {
        "model": model,
        "system": system_message,
        "messages": converted_messages,
    }
    if stream:
        request_body["stream"] = True
    request_body["tools"] = [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
        }
        for tool in tools.model_tools(converted_messages)
    ]
    request_body["max_tokens"] = request_output_tokens(runtime, model)
    request_body.update(reasoning_request_fields(runtime, model))
    fit_output_to_context(request_body, model)
    if runtime.get("promptCaching") is True:
        request_body["cache_control"] = {"type": "ephemeral"}

    return messages_request(runtime, request_body, stream=stream)


def request_body(request: urllib.request.Request) -> dict[str, Any]:
    """Return the structured body attached to a Request, decoding JSON only if absent."""
    attached = getattr(request, "_pepsi_body", None)
    if isinstance(attached, dict):
        return attached
    if isinstance(request.data, (bytes, bytearray, str)):
        parsed = json.loads(request.data)
        if isinstance(parsed, dict):
            return parsed
    return {}


def messages_request(runtime: dict[str, Any], body: dict[str, Any], *, stream: bool = False) -> urllib.request.Request:
    request = urllib.request.Request(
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
    request._pepsi_body = body  # type: ignore[attr-defined]
    return request
