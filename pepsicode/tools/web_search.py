from __future__ import annotations

import json
import os
import urllib.error

from pepsicode.cancellation import cancellable_response
from pepsicode.execution.external import tavily_search
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import int_range, obj_schema, prop, req_str

MAX_RESULTS = 10
_HTTP_ERRORS = {
    401: "Invalid Tavily API key.",
    429: "Tavily rate limit reached.",
    432: "Tavily usage limit reached.",
    433: "Tavily usage limit reached.",
}


def _validate(input_data: dict) -> dict:
    return {
        "query": req_str(input_data, "query", strip=True, msg="query is required and must be non-empty"),
        "num_results": int_range(input_data, "num_results", 1, MAX_RESULTS, 5),
    }


def _run(input_data: dict, context) -> ToolResult:
    if not (key := os.environ.get("TAVILY_API_KEY", "").strip()):
        return ToolResult(False, "Tavily API key is not configured. Set TAVILY_API_KEY and restart PepsiCode.")
    try:
        with cancellable_response(
            tavily_search(input_data["query"], input_data["num_results"], key, context=context)
        ) as resp:
            raw = resp.read(1_000_001)
            context.effect_state = "completed"
        if len(raw) > 1_000_000:
            return ToolResult(False, "Tavily response exceeded the size limit.")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            return ToolResult(False, "Tavily returned an invalid response.")
        lines = [f"Search results for: {input_data['query']}", ""]
        for r in payload["results"][: input_data["num_results"]]:
            if not isinstance(r, dict):
                continue
            title, url, content = r.get("title"), r.get("url"), r.get("content")
            if isinstance(title, str) and isinstance(url, str) and url.startswith(("https://", "http://")):
                lines.extend(
                    [
                        f"{len(lines) // 4 + 1}. {title[:300]}",
                        f"   URL: {url[:2000]}",
                        f"   {content[:1000] if isinstance(content, str) else ''}",
                        "",
                    ]
                )
        return (
            ToolResult(True, "\n".join(lines))
            if len(lines) > 2
            else ToolResult(False, "Tavily returned no usable results.")
        )
    except urllib.error.HTTPError as error:
        if 400 <= error.code < 500:
            context.effect_state = "completed"
        return ToolResult(False, _HTTP_ERRORS.get(error.code, f"Tavily request failed (HTTP {error.code})."))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ToolResult(False, "Tavily returned an invalid JSON response.")
    except urllib.error.URLError:
        return ToolResult(False, "Tavily request failed; check network access.")


web_search_tool = ToolDefinition(
    name="web_search",
    description="Search the web using Tavily. Requires TAVILY_API_KEY; searches consume Tavily credits.",
    input_schema=obj_schema(
        {
            "query": prop("string", "The search query"),
            "num_results": prop("number", "Number of results to return (1-10, default: 5)"),
        },
        ["query"],
    ),
    validator=_validate,
    run=_run,
)
