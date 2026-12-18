"""Approval and URL checks for operations beyond the filesystem/process services."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.request
from urllib.parse import urlsplit

from pepsicode.execution.runtime import current_scope, current_tool_context, run_policy_checkpoint


def _bounded_timeout(scope, timeout):
    if scope:
        scope.check_cancelled()
        if scope.deadline is not None:
            return min(timeout, max(0.01, scope.deadline - time.monotonic()))
    return timeout


def tavily_search(query: str, num_results: int, key: str, *, context=None, timeout=30):
    if (
        not isinstance(query, str)
        or not query.strip()
        or not isinstance(num_results, int)
        or not 1 <= num_results <= 10
    ):
        raise ValueError("Invalid Tavily search parameters")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Tavily API key is required")
    context = context or current_tool_context()
    target = "https://api.tavily.com/search"
    body = json.dumps(
        {
            "query": query,
            "max_results": num_results,
            "search_depth": "basic",
            "auto_parameters": False,
            "include_raw_content": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        target, data=body, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST"
    )
    authorize(context, "Tavily search", target, mutating=False)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise PermissionError("Tavily search redirects are not allowed")

    scope = getattr(context, "execution", None) or current_scope()
    response = urllib.request.build_opener(NoRedirect()).open(request, timeout=_bounded_timeout(scope, timeout))
    if context is not None:
        context.effect_state = "completed"
    return response


def authorize(context, operation: str, target: str, *, mutating: bool):
    scope = (getattr(context, "execution", None) if context is not None else None) or current_scope()
    if scope:
        scope.check_cancelled()
        if scope.worker_sandbox:
            raise PermissionError("External network requests are unavailable to hardened Workers")
    perms = (context.permissions if context is not None else None) or (scope.permissions if scope else None)
    if mutating:
        if scope and scope.has_unknown:
            raise PermissionError("Resolve the previous unknown operation before external mutations")
        if perms is None:
            raise PermissionError("External mutation requires an explicit approval provider")
        mode = perms.mode
        outcome = perms.check_external_action(operation, target)
        if outcome.is_denied or outcome.is_unavailable:
            raise PermissionError(outcome.denial_message(scope=operation))
        if perms.mode != mode:
            raise PermissionError("Permissions changed during external action approval")
    if scope:
        scope.check_cancelled()
        run_policy_checkpoint(scope, kind="network", url=target, action=operation, mutating=mutating)
        scope.record("external/prepared", operation=operation, target=target, mutating=mutating)


def urlopen(request, *, context=None, timeout=30, validate_url=None):
    context = context or current_tool_context()
    is_req = isinstance(request, urllib.request.Request)
    target, method = (request.full_url, request.get_method()) if is_req else (str(request), "GET")
    parsed = urlsplit(target)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("External requests require an HTTP(S) URL without embedded credentials")
    if validate_url is not None:
        allowed, reason = validate_url(target)
        if not allowed:
            raise PermissionError(reason)
    mutation = method not in {"GET", "HEAD", "OPTIONS"}
    details = target
    if mutation:
        body = (request.data or b"") if is_req else b""
        details += f"\nbody SHA256: {hashlib.sha256(body).hexdigest()}\n{body[:2000].decode('utf-8', errors='replace')}"
    authorize(context, f"HTTP {method}", details, mutating=mutation)
    scope = (getattr(context, "execution", None) if context is not None else None) or current_scope()

    class CheckedRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            new = urlsplit(newurl)
            if new.scheme not in {"http", "https"} or new.username or new.password:
                raise PermissionError("Unsafe redirect refused")
            if validate_url is not None:
                ok, why = validate_url(newurl)
                if not ok:
                    raise PermissionError(why)
            if mutation and (new.scheme, new.netloc, new.path, new.query) != (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.query,
            ):
                raise PermissionError("Redirect of an approved external mutation refused")
            run_policy_checkpoint(scope, kind="network", url=newurl, action=f"HTTP {method}", mutating=mutation)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if context is not None and mutation:
        context.effect_state = "unknown"
    response = urllib.request.build_opener(CheckedRedirect()).open(request, timeout=_bounded_timeout(scope, timeout))
    if context is not None and not mutation:
        context.effect_state = "completed"
    return response
