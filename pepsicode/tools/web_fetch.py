from __future__ import annotations

import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

from pepsicode.cancellation import cancellable_response
from pepsicode.execution.external import urlopen
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._output import truncate_output
from pepsicode.tools._schema import int_range, obj_schema, prop, req_str
from pepsicode.version import VERSION

MAX_CONTENT_LENGTH = 50000
MAX_REDIRECTS = 5
_BLOCKED_PREFIXES = ("localhost", "127.", "10.", "192.168.", "172.16.", "0.0.0.0", "::1", "fe80:")
_HTML_ENTITIES = (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"))


def _is_safe_url(url: str) -> tuple[bool, str]:
    try:
        hostname = urlparse(url).hostname
        if not hostname:
            return False, "Invalid URL: no hostname"
        if any(hostname.startswith(p) for p in _BLOCKED_PREFIXES):
            return False, f"Access to internal addresses blocked: {hostname}"
        return True, "OK"
    except Exception as e:
        return False, f"URL validation failed: {e}"


def _validate(input_data: dict) -> dict:
    url = req_str(input_data, "url")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must start with http:// or https://")
    return {"url": url, "max_chars": int_range(input_data, "max_chars", 100, MAX_CONTENT_LENGTH, 10000)}


def _extract_text_from_html(html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    for src, dst in _HTML_ENTITIES:
        text = text.replace(src, dst)
    return re.sub(r"\s+", " ", text).strip()


def _run(input_data: dict, context) -> ToolResult:
    url, max_chars = input_data["url"], input_data["max_chars"]
    is_safe, reason = _is_safe_url(url)
    if not is_safe:
        return ToolResult(ok=False, output=f"Security Error: {reason}\nURL: {url}")
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"pepsicode/{VERSION} (Terminal Coding Assistant)",
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            },
        )
        with cancellable_response(urlopen(req, context=context, timeout=30, validate_url=_is_safe_url)) as response:
            ctype = response.headers.get("Content-Type", "")
            charset = ctype.split("charset=")[1].split(";")[0].strip() if "charset=" in ctype else "utf-8"
            raw = response.read()
            try:
                text = raw.decode(charset, errors="replace")
            except (LookupError, UnicodeDecodeError):
                text = raw.decode("utf-8", errors="replace")
            if "text/html" in ctype:
                text = _extract_text_from_html(text)
            truncated = len(text) > max_chars
            text = truncate_output(text, max_chars, f"\n\n... [Content truncated at {max_chars} chars]")
            header = f"URL: {url}\nCONTENT_TYPE: {ctype}\nSTATUS: {response.status}\nCHARS: {len(text)}\nTRUNCATED: {'yes' if truncated else 'no'}\n"
            return ToolResult(ok=True, output=header + text)
    except urllib.error.HTTPError as e:
        return ToolResult(ok=False, output=f"HTTP Error {e.code}: {e.reason}\nURL: {url}")
    except urllib.error.URLError as e:
        return ToolResult(ok=False, output=f"Failed to fetch URL: {e.reason}\nURL: {url}")
    except Exception as e:
        return ToolResult(ok=False, output=f"Error fetching URL: {e}\nURL: {url}")


web_fetch_tool = ToolDefinition(
    name="web_fetch",
    description="Fetch content from a URL. Supports HTML (extracted to text), JSON, and plain text. Useful for reading documentation, APIs, or web content.",
    input_schema=obj_schema(
        {
            "url": prop("string", "The URL to fetch content from"),
            "max_chars": prop("number", "Maximum characters to return (default: 10000)"),
        },
        ["url"],
    ),
    validator=_validate,
    run=_run,
)
