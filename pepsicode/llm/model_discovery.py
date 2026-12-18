"""Discover model IDs, display names and capabilities from the configured API."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from pepsicode.atomic_io import atomic_write_json
from pepsicode.llm.providers import auth_headers

CACHE_SECONDS, CAPABILITY_CACHE_SECONDS = 300, 7 * 24 * 60 * 60


def _pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _cache_path(runtime: dict) -> Any:
    from pepsicode import config

    identity = json.dumps(
        [runtime.get(k) for k in ("baseUrl", "modelsUrl", "authType", "authToken", "apiKey")], ensure_ascii=False
    ).encode("utf-8")
    return config.PEPSI_CODE_DIR / "model-capabilities" / f"{hashlib.sha256(identity).hexdigest()}.json"


def _load_capability_cache(runtime: dict) -> list[dict]:
    try:
        path = _cache_path(runtime)
        if path.stat().st_size > 4 * 1024 * 1024:
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not 0 <= time.time() - raw["updatedAt"] <= CAPABILITY_CACHE_SECONDS or not isinstance(raw["models"], list):
            return []
        return [
            {k: i[k] for k in ("id", "contextWindow", "maxOutputTokens") if k in i and (k == "id" or _pos_int(i[k]))}
            for i in raw["models"]
            if isinstance(i, dict) and isinstance(i.get("id"), str)
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _save_capability_cache(runtime: dict, models: list[dict]) -> None:
    path = _cache_path(runtime)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"updatedAt": time.time(), "models": models}, indent=None, trailing_newline=False)
    except OSError:
        pass


class ModelDiscoveryError(ValueError):
    """A controlled, credential-free diagnostic suitable for the UI."""


def _supported(value: Any) -> bool:
    return value is True or (isinstance(value, dict) and value.get("supported") is True)


def _valid_token(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
    )


def _levels(value: Any) -> list[str]:
    return list(dict.fromkeys(i for i in value if _valid_token(i))) if isinstance(value, list) else []


def parse_model_metadata(item: dict[str, Any]) -> dict[str, Any]:
    identifier = item.get("id")
    if not _valid_token(identifier):
        raise ModelDiscoveryError("模型列表包含无效 id")
    caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
    thinking = caps.get("thinking") if isinstance(caps.get("thinking"), dict) else {}
    types = thinking.get("types") if isinstance(thinking.get("types"), dict) else {}
    effort = item.get("effort") if isinstance(item.get("effort"), dict) else {}
    levels = _levels(effort.get("supported_levels"))
    if not levels and isinstance(cap_eff := caps.get("effort"), dict):
        levels = _levels([k for k, v in cap_eff.items() if k != "supported" and _supported(v)])
    mode = (
        "adaptive"
        if _supported(types.get("adaptive"))
        else "budget_effort"
        if _supported(types.get("enabled")) and levels and not effort
        else "effort"
        if levels
        else "none"
    )
    profile: dict[str, Any] = {
        "id": identifier,
        "name": identifier,
        "reasoningMode": mode,
        "reasoningLevels": levels,
        "supportsThinkingOff": _supported(types.get("disabled")) or effort.get("supports_disabled") is True,
        "capabilitySource": "api",
    }
    if isinstance(mods := item.get("input_modalities", caps.get("input_modalities")), list) and all(
        isinstance(v, str) for v in mods
    ):
        profile["inputModalities"] = mods
    if isinstance(effort.get("default_level"), str) and effort["default_level"] in levels:
        profile["defaultEffort"] = effort["default_level"]
    if isinstance(dn := item.get("name") or item.get("display_name"), str) and dn.strip():
        profile["name"] = "".join(c for c in dn if ord(c) >= 32 and ord(c) != 127)
    containers = [item, *(c for c in (item.get("limits"), item.get("top_provider"), caps) if isinstance(c, dict))]
    for target, sources in (
        ("contextWindow", ("context_window", "context_length", "max_context_length", "max_model_len")),
        ("maxOutputTokens", ("max_output_tokens", "max_tokens", "max_completion_tokens", "output_token_limit")),
    ):
        val = next((v for c in containers for s in sources if _pos_int(v := c.get(s))), None)
        if val is not None:
            profile[target] = val
    return profile


def _models_urls(runtime: dict) -> list[str]:
    base = str(runtime["baseUrl"]).rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ModelDiscoveryError("API 地址必须为不含内嵌凭据的 HTTP(S) 地址")
    explicit = runtime.get("modelsUrl")
    if explicit is False:
        raise ModelDiscoveryError("当前配置未启用模型列表接口，请显式配置 models 或设置可用的 modelsUrl")
    if explicit:
        target = urllib.parse.urljoin(base + "/", explicit)
        dest = urllib.parse.urlsplit(target)
        if (dest.scheme, dest.netloc) != (parsed.scheme, parsed.netloc):
            raise ModelDiscoveryError("modelsUrl 必须与 API 地址同源，避免把凭据发送给其他服务")
        return [target]
    if parsed.path.rstrip("/").endswith("/anthropic"):
        parent = base[: -len("/anthropic")]
        return [base + "/v1/models", parent + "/models", parent + "/v1/models"]
    return [base + "/models"] if parsed.path.rstrip("/").endswith("/v1") else [base + "/v1/models", base + "/models"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def refresh_model_catalog(runtime: dict[str, Any], *, force: bool = False) -> None:
    if not force and "_catalogCheckedAt" in runtime and runtime["_catalogCheckedAt"] + CACHE_SECONDS > time.monotonic():
        return
    runtime["_catalogCheckedAt"] = time.monotonic()
    runtime["_cachedModelCapabilities"] = _load_capability_cache(runtime)
    try:
        urls = _models_urls(runtime)
        headers = {"Accept": "application/json", "anthropic-version": "2023-06-01"}
        if runtime.get("provider"):
            headers.update(auth_headers(runtime))
        elif runtime.get("apiKey"):
            headers.update({"x-api-key": runtime["apiKey"], "Authorization": f"Bearer {runtime['apiKey']}"})
        elif runtime.get("authToken"):
            headers["Authorization"] = f"Bearer {runtime['authToken']}"
        opener, collected, selected_url = urllib.request.build_opener(_NoRedirect()), [], ""
        for index, url in enumerate(urls):
            try:
                for _page in range(50):
                    with opener.open(urllib.request.Request(url, headers=headers, method="GET"), timeout=5) as resp:
                        body = resp.read(4 * 1024 * 1024 + 1)
                    if len(body) > 4 * 1024 * 1024:
                        raise ModelDiscoveryError("模型列表响应过大")
                    data = json.loads(body)
                    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                        raise ModelDiscoveryError("模型列表响应缺少 data 数组")
                    collected.extend(parse_model_metadata(i) for i in data["data"] if isinstance(i, dict))
                    selected_url = url
                    if not data.get("has_more"):
                        break
                    after = data.get("last_id")
                    if not isinstance(after, str) or not after:
                        raise ModelDiscoveryError("分页响应缺少 last_id")
                    parts = urllib.parse.urlsplit(url)
                    query = dict(urllib.parse.parse_qsl(parts.query))
                    if query.get("after_id") == after:
                        raise ModelDiscoveryError("模型列表分页没有前进")
                    query["after_id"] = after
                    url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
                else:
                    raise ModelDiscoveryError("模型列表分页超过限制")
                break
            except urllib.error.HTTPError as error:
                status = error.code
                error.close()
                if status in {404, 405} and not collected and index + 1 < len(urls):
                    continue
                raise ModelDiscoveryError(f"模型列表接口返回 HTTP {status}") from None
        runtime["_discoveredModels"] = list({i["id"]: i for i in collected}.values())
        fresh = [
            {k: i[k] for k in ("id", "contextWindow", "maxOutputTokens") if k in i}
            for i in runtime["_discoveredModels"]
            if "contextWindow" in i or "maxOutputTokens" in i
        ]
        if fresh:
            _save_capability_cache(runtime, fresh)
        runtime["_catalogAuthoritative"], runtime["catalogUrl"], runtime["catalogError"] = True, selected_url, ""
    except (ValueError, OSError, urllib.error.URLError, TimeoutError) as error:
        detail = str(error) if isinstance(error, ModelDiscoveryError) else "网络连接失败或响应不是有效 JSON"
        fallback = (
            "正在使用上次成功读取的列表。"
            if runtime.get("_catalogAuthoritative")
            else "仅显示本地配置（未验证可用性）。"
        )
        runtime["catalogError"] = f"无法读取模型列表：{detail}。可刷新重试；{fallback}"
