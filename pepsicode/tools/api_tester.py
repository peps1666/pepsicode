from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from typing import Any

from pepsicode.cancellation import cancellable_response
from pepsicode.execution.external import urlopen
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._output import truncate_output
from pepsicode.tools._schema import enum_opt, int_range, obj_schema, prop, req_str

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")


def _format_body(body: Any) -> str:
    if body is None:
        return ""
    if isinstance(body, (dict, list)):
        return json.dumps(body, indent=2, ensure_ascii=False)
    if isinstance(body, str):
        try:
            return json.dumps(json.loads(body), indent=2, ensure_ascii=False)
        except (json.JSONDecodeError, TypeError):
            return body[:1000]
    return str(body)[:1000]


def _build_request(method: str, url: str, headers: dict, body: Any, auth: dict | None = None) -> urllib.request.Request:
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        else:
            data = body.encode("utf-8") if isinstance(body, str) else body
    if auth:
        auth_type = auth.get("type", "bearer")
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {auth.get('token', '')}"
        elif auth_type == "basic":
            creds = f"{auth.get('username', '')}:{auth.get('password', '')}"
            headers["Authorization"] = f"Basic {base64.b64encode(creds.encode()).decode()}"
        elif auth_type == "api_key":
            headers[auth.get("key_name", "X-API-Key")] = auth.get("key", "")
    return urllib.request.Request(url, data=data, headers=headers, method=method)


def _validate_response(response_text: str, expected_schema: dict | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"valid": True, "errors": []}
    try:
        parsed = json.loads(response_text)
    except (json.JSONDecodeError, TypeError):
        return {**result, "is_json": False, "errors": ["Response is not valid JSON"]}
    result.update(is_json=True, parsed=parsed)
    for key, expected_type in (expected_schema or {}).items():
        if key not in parsed:
            result["errors"].append(f"Missing required field: {key}")
            result["valid"] = False
        elif (actual := type(parsed[key]).__name__) != expected_type:
            result["errors"].append(f"Field '{key}': expected {expected_type}, got {actual}")
            result["valid"] = False
    return result


def _validate(input_data: dict) -> dict:
    method = enum_opt(input_data, "method", _METHODS, "GET", upper=True)
    url = req_str(input_data, "url")
    headers = input_data.get("headers", {})
    if not isinstance(headers, dict):
        raise ValueError("headers must be a dictionary")
    auth = input_data.get("auth")
    if auth and not isinstance(auth, dict):
        raise ValueError("auth must be a dictionary")
    return {
        "method": method,
        "url": url,
        "headers": headers,
        "body": input_data.get("body"),
        "auth": auth,
        "expected_status": int(input_data.get("expected_status", 200)),
        "expected_schema": input_data.get("expected_schema"),
        "timeout": int_range(input_data, "timeout", 1, 120, 30, suffix=" seconds"),
    }


def _run(input_data: dict, context) -> ToolResult:
    method, url, headers = input_data["method"], input_data["url"], input_data["headers"]
    body, auth, expected_status = input_data["body"], input_data["auth"], input_data["expected_status"]
    expected_schema, timeout = input_data.get("expected_schema"), input_data["timeout"]
    lines = ["🔌 API Tester", "=" * 60, "", "Request:", f"  Method: {method}", f"  URL: {url}"]
    if headers:
        lines.extend(["  Headers:", "\n".join(f"  {k}: {v}" for k, v in headers.items())])
    if auth:
        lines.append(f"  Auth: {auth.get('type', 'unknown')}")
    if body:
        lines.extend(["  Body:", _format_body(body)])
    lines.extend(["", "-" * 60, ""])
    start_time = time.time()
    try:
        req = _build_request(method, url, headers.copy(), body, auth)
        with cancellable_response(urlopen(req, context=context, timeout=timeout)) as response:
            status_code, response_headers = response.status, dict(response.headers)
            response_body = response.read().decode("utf-8", errors="replace")
            context.effect_state = "completed"
    except urllib.error.HTTPError as e:
        status_code = e.code
        response_headers = dict(e.headers) if hasattr(e, "headers") else {}
        try:
            response_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            response_body = str(e.reason)
    except urllib.error.URLError as e:
        return ToolResult(ok=False, output="\n".join(lines) + f"鉂?Request failed: {e.reason}\n\nURL: {url}")
    except Exception as e:
        return ToolResult(ok=False, output="\n".join(lines) + f"鉂?Error: {e}\n\nURL: {url}")
    status_label = "OK" if status_code == expected_status else f"X (expected {expected_status})"
    lines.extend(
        [
            "Response:",
            f"  Status: {status_code} {status_label}",
            f"  Time: {int((time.time() - start_time) * 1000)}ms",
            "",
        ]
    )
    if response_headers:
        lines.append("  Headers:")
        for key in ("Content-Type", "Content-Length"):
            if val := response_headers.get(key, ""):
                lines.append(f"    {key}: {val}")
    validation: dict[str, Any] = {}
    if response_body:
        validation = _validate_response(response_body, expected_schema)
        if validation.get("is_json"):
            lines.extend(["", "  Response Body (JSON):", _format_body(validation.get("parsed", response_body))])
            if expected_schema:
                lines.append("")
                if validation["valid"]:
                    lines.append("  ✓ Schema validation passed")
                else:
                    lines.extend(["  ✗ Schema validation failed:", *(f"    - {err}" for err in validation["errors"])])
        else:
            lines.extend(["", "  Response Body:", truncate_output(response_body, 2000, "\n\n  ... (truncated)")])
    lines.extend(["", "-" * 60, ""])
    status_ok, schema_ok = status_code == expected_status, not expected_schema or validation.get("valid", True)
    if status_ok and schema_ok:
        lines.append("✓ API test passed!")
    else:
        lines.append("鉂?API test failed:")
        if not status_ok:
            lines.append(f"  - Expected status {expected_status}, got {status_code}")
        if not schema_ok:
            lines.append("  - Schema validation failed")
    return ToolResult(ok=status_ok and schema_ok, output="\n".join(lines))


api_tester_tool = ToolDefinition(
    name="api_tester",
    description="Test HTTP API endpoints with full request/response inspection. Supports all HTTP methods, authentication, body validation, and schema checking.",
    input_schema=obj_schema(
        {
            "method": prop("string", "HTTP method (default: GET)", enum=list(_METHODS)),
            "url": prop("string", "API endpoint URL"),
            "headers": prop("object", "Request headers"),
            "body": prop(desc="Request body (dict, list, or string)"),
            "auth": prop(
                "object",
                "Authentication config: {type: 'bearer'|'basic'|'api_key', ...}",
                properties={k: prop("string") for k in ("type", "token", "username", "password", "key", "key_name")},
            ),
            "expected_status": prop("number", "Expected HTTP status code (default: 200)"),
            "expected_schema": prop("object", "Expected response schema as {field: type} map"),
            "timeout": prop("number", "Request timeout in seconds (default: 30)"),
        },
        ["url"],
    ),
    validator=_validate,
    run=_run,
)
