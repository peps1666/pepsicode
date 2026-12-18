"""Model capabilities and translation of UI reasoning choices to Messages API fields."""

from __future__ import annotations

from typing import Any

from pepsicode.context.tokens import DEFAULT_CONTEXT_WINDOWS
from pepsicode.llm.providers import commit_provider, provider_runtime

BUDGETS = {"low": 1024, "medium": 4096, "high": 16384}
AUTO_OUTPUT_TOKENS, UNKNOWN_OUTPUT_TOKENS = 65536, 32768


def _pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _probed_output_tokens(runtime: dict[str, Any], model: str) -> int | None:
    probed = runtime.get("_probedMaxOutputTokens")
    return probed[model] if isinstance(probed, dict) and _pos_int(probed.get(model)) else None


def output_token_limit_source(runtime: dict[str, Any], model: str) -> str:
    if runtime.get("maxOutputTokens") is not None:
        return "config"
    if (
        isinstance(src := model_capabilities(runtime, model).get("limitSources", {}).get("maxOutputTokens"), str)
        and src
    ):
        return src
    return "probed" if _probed_output_tokens(runtime, model) is not None else "fallback"


def request_output_tokens(runtime: dict[str, Any], model: str) -> int:
    maximum = model_capabilities(runtime, model).get("maxOutputTokens")
    maximum = maximum if _pos_int(maximum) else None
    if (configured := runtime.get("maxOutputTokens")) is not None:
        if not _pos_int(configured):
            raise ValueError("maxOutputTokens must be a positive integer")
        if maximum is not None and configured > maximum:
            raise ValueError(f"maxOutputTokens {configured} exceeds the model's advertised maximum {maximum}")
        return configured
    if maximum is not None:
        return min(AUTO_OUTPUT_TOKENS, maximum)
    return (
        min(UNKNOWN_OUTPUT_TOKENS, probed)
        if (probed := _probed_output_tokens(runtime, model)) is not None
        else UNKNOWN_OUTPUT_TOKENS
    )


def update_context_window(runtime: dict[str, Any], manager: Any) -> None:
    if manager is None:
        return
    model = runtime["model"]
    try:
        req = request_output_tokens(runtime, model)
        manager.output_reserve = reasoning_request_fields(runtime, model).get("max_tokens", req)
    except ValueError:
        manager.output_reserve = 0
    caps = model_capabilities(runtime, model)
    if _pos_int(window := caps.get("contextWindow")):
        manager.context_window = window
        manager.context_window_is_estimate = caps["limitSources"].get("contextWindow") in {"cache", "last-api"}
    else:
        manager.context_window = DEFAULT_CONTEXT_WINDOWS.get(model, DEFAULT_CONTEXT_WINDOWS["default"])
        manager.context_window_is_estimate = model not in DEFAULT_CONTEXT_WINDOWS


def model_selection_error(runtime: dict[str, Any], model: str | None = None) -> str | None:
    model = model if model is not None else runtime.get("model", "")
    if not runtime.get("_catalogAuthoritative") or any(i["id"] == model for i in runtime.get("_discoveredModels", [])):
        return None
    return f"当前接口返回的模型列表中没有 {model!r}（来源：{runtime.get('modelSource', '当前配置')}）。请使用 /model 选择接口实际返回的模型，或刷新列表。"


def image_input_error(runtime: dict[str, Any], model: str | None = None) -> str | None:
    model = model or runtime.get("model", "")
    if isinstance(mods := model_capabilities(runtime, model).get("inputModalities"), list):
        return None if "image" in mods else f"模型 {model} 的能力列表不包含图片输入；请先切换支持图片的模型。"
    if runtime.get("provider") == "deepseek" and model == "deepseek-v4-pro":
        return "deepseek-v4-pro 不处理图片；请用 /model 切换到 deepseek-flash 后重发。"
    return None


def model_capabilities(runtime: dict[str, Any], model: str) -> dict[str, Any]:
    configured = next((i for i in runtime.get("models", []) if isinstance(i, dict) and i.get("id") == model), {})
    discovered: dict[str, Any] = next((i for i in runtime.get("_discoveredModels", []) if i["id"] == model), {})
    cached: dict[str, Any] = next((i for i in runtime.get("_cachedModelCapabilities", []) if i.get("id") == model), {})
    profile, sources = {**configured, **discovered}, {}
    for field in ("contextWindow", "maxOutputTokens"):
        for src, data in (("config", configured), ("api", discovered), ("cache", cached)):
            if field not in data:
                continue
            val = data[field]
            if not _pos_int(val):
                if src == "config":
                    raise ValueError(f"{field} must be a positive integer for {model}")
                continue
            profile[field] = val
            sources[field] = "last-api" if src == "api" and runtime.get("catalogError") else src
            break
    profile["limitSources"] = sources
    if discovered.get("reasoningMode") == "none" and configured.get("reasoningMode"):
        profile.update(
            {k: v for k, v in configured.items() if k in {"reasoningMode", "reasoningLevels", "supportsThinkingOff"}}
        )
        profile["capabilitySource"] = "config"
    mode = profile.get("reasoningMode", "none")
    if mode not in {"none", "budget", "budget_effort", "adaptive", "effort", "output_effort"}:
        raise ValueError(f"Invalid reasoningMode for {model}: {mode}")
    levels = profile.get("reasoningLevels", list(BUDGETS) if mode == "budget" else [])
    if not isinstance(levels, list) or any(
        not isinstance(lv, str) or not lv or any(c.isspace() or ord(c) < 32 for c in lv) for lv in levels
    ):
        raise ValueError(f"Invalid reasoningLevels for {model}")
    if mode == "budget" and any(lv not in BUDGETS for lv in levels):
        raise ValueError(f"Invalid budget levels for {model}")
    choices = [
        "default",
        *(["off"] if profile.get("supportsThinkingOff", False) else []),
        *(levels if mode != "none" else []),
    ]
    return {
        **profile,
        "id": model,
        "name": profile.get("name", model),
        "reasoningMode": mode,
        "reasoningLevels": list(dict.fromkeys(choices)),
    }


def model_catalog(runtime: dict[str, Any]) -> list[dict[str, Any]]:
    if runtime.get("_catalogAuthoritative"):
        return [model_capabilities(runtime, i["id"]) for i in runtime.get("_discoveredModels", [])]
    names = [
        runtime["model"],
        runtime.get("fallbackModel"),
        *(i.get("id") if isinstance(i, dict) else i for i in runtime.get("models", [])),
    ]
    return [
        model_capabilities(runtime, n)
        for n in dict.fromkeys(names)
        if isinstance(n, str) and n and not model_selection_error(runtime, n)
    ]


def model_display_name(runtime: dict[str, Any], model: str | None = None) -> str:
    return str(model_capabilities(runtime, model or runtime["model"])["name"])


def validate_model_settings(runtime: dict[str, Any], model: Any, effort: Any) -> None:
    if not isinstance(model, str) or not model.strip() or len(model) > 200 or any(c.isspace() for c in model):
        raise ValueError("Model must be a non-empty ID without whitespace (up to 200 characters)")
    if effort not in model_capabilities(runtime, model)["reasoningLevels"]:
        raise ValueError(f"Reasoning effort {effort!r} is not supported for {model}")
    request_output_tokens(runtime, model)
    reasoning_request_fields({**runtime, "reasoningEffort": effort}, model)


def apply_model_settings(
    runtime: dict[str, Any],
    model: str,
    effort: str,
    *,
    messages: list | None = None,
    context_manager: Any = None,
    provider: str | None = None,
) -> None:
    candidate = provider_runtime(runtime, provider)
    validate_model_settings(candidate, model, effort)
    if problem := model_selection_error(candidate, model):
        raise ValueError(problem)
    if (model != runtime["model"] or candidate is not runtime) and messages is not None:
        messages[:] = [m for m in messages if m.get("role") != "assistant_thinking"]
    commit_provider(runtime, candidate)
    runtime.update({"model": model, "reasoningEffort": effort})
    if context_manager is not None:
        context_manager.update_model(model)
        update_context_window(runtime, context_manager)


def reasoning_request_fields(runtime: dict[str, Any], model: str) -> dict[str, Any]:
    effort, caps = runtime.get("reasoningEffort", "default"), model_capabilities(runtime, model)
    if effort not in caps["reasoningLevels"] and model == runtime.get("model"):
        raise ValueError(f"当前接口没有声明思考档位 {effort!r}，请使用 /effort 选择接口返回的档位或默认设置")
    if effort == "default" or effort not in caps["reasoningLevels"]:
        return {}
    if effort == "off":
        return {"thinking": {"type": "disabled"}}
    mode = caps["reasoningMode"]
    if mode == "output_effort":
        return {"output_config": {"effort": effort}}
    if mode in {"budget", "budget_effort"}:
        budget, maximum = BUDGETS[effort] if mode == "budget" else 1024, request_output_tokens(runtime, model)
        if (
            runtime.get("maxOutputTokens") is None
            and caps.get("maxOutputTokens") is None
            and _probed_output_tokens(runtime, model) is None
        ):
            maximum = max(maximum, budget + 4096)
        if maximum <= budget:
            raise ValueError(f"maxOutputTokens must exceed the {budget}-token thinking budget for {effort}")
        return {
            "thinking": {"type": "enabled", "budget_tokens": budget},
            "max_tokens": maximum,
            **({"output_config": {"effort": effort}} if mode == "budget_effort" else {}),
        }
    return {
        "thinking": {"type": "adaptive", "display": "summarized"} if mode == "adaptive" else {"type": "enabled"},
        "output_config": {"effort": effort},
        "max_tokens": request_output_tokens(runtime, model),
    }
