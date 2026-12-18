"""Session-aware model commands shared by interactive and piped terminals."""

from __future__ import annotations

from typing import Any

from pepsicode.config import save_mini_code_settings
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import (
    apply_model_settings,
    model_capabilities,
    model_catalog,
    model_selection_error,
    output_token_limit_source,
    reasoning_request_fields,
    request_output_tokens,
    update_context_window,
    validate_model_settings,
)
from pepsicode.llm.providers import model_settings_snapshot, provider_catalog, provider_runtime


def update_session_model_settings(
    *,
    runtime: dict,
    model_adapter: Any,
    model: str,
    effort: str,
    persist: bool = False,
    messages: list | None = None,
    context_manager: Any = None,
    provider: str | None = None,
) -> None:
    if model_adapter is None or isinstance(model_adapter, MockModelAdapter):
        raise ValueError("Mock 模式下无法修改模型设置")
    cand = provider_runtime(runtime, provider)
    validate_model_settings(cand, model, effort)
    if problem := model_selection_error(cand, model):
        raise ValueError(problem)
    if persist:
        save_mini_code_settings(
            {
                "model": model,
                "reasoningEffort": effort,
                **({"provider": cand["provider"]} if cand.get("provider") else {}),
            }
        )
    apply_model_settings(runtime, model, effort, messages=messages, context_manager=context_manager, provider=provider)
    runtime["modelSource"] = "pepsicode 默认设置" if persist else "当前会话选择"


def handle_model_command(
    user_input: str,
    *,
    runtime: dict | None,
    model_adapter: Any,
    messages: list | None = None,
    context_manager: Any = None,
) -> str | None:
    parts = user_input.split()
    if not parts or parts[0] not in {"/model", "/effort", "/provider"}:
        return None
    cmd, *args = parts
    if cmd == "/provider" and args == ["add"]:
        return "请直接运行 pepsicode，在交互终端输入 /provider add 打开逐步配置引导。API Key 不应放在命令参数中。"
    if runtime is None or model_adapter is None or isinstance(model_adapter, MockModelAdapter):
        return "Model settings unavailable in mock/unconfigured mode. Configure an API and restart pepsicode."
    if cmd == "/provider":
        if not args or args == ["list"]:
            body = "\n".join(
                f"{e['name']} ({e['id']})：{'已配置' if e['configured'] else '缺少 API Key'}"
                for e in provider_catalog(runtime)
            )
            return f"当前服务商：{runtime.get('provider', '单接口配置')}\n{body or '请在 settings.json 的 providers 中配置 DeepSeek、Kimi、GLM、千问。'}"
        persist = args[-1] == "--save"
        vals = args[:-1] if persist else args
        if len(vals) not in {1, 2}:
            return "usage: /provider <deepseek|kimi|glm|qwen|custom|custom-*> [model-id] [--save]; /provider add 打开配置引导"
        try:
            cand = provider_runtime(runtime, vals[0])
            refresh_model_catalog(cand)
            model = vals[1] if len(vals) == 2 else cand.get("model", "")
            if not model or model_selection_error(cand, model):
                return f"{cand.get('catalogError', '')}\n请指定模型：/provider {vals[0]} <model-id>\n" + "\n".join(
                    f"{i['name']} ({i['id']})" for i in model_catalog(cand)
                )
            update_session_model_settings(
                runtime=runtime,
                model_adapter=model_adapter,
                model=model,
                effort="default",
                provider=vals[0],
                persist=persist,
                messages=messages,
                context_manager=context_manager,
            )
            return f"已切换：{model_settings_snapshot(runtime)}。下一轮生效。"
        except (ValueError, OSError) as error:
            return f"服务商设置未修改：{error}"
    if not args:
        caps = model_capabilities(runtime, runtime["model"])
        if cmd == "/model":
            src = caps.get("limitSources", {})
            req_lim = reasoning_request_fields(runtime, runtime["model"]).get(
                "max_tokens", request_output_tokens(runtime, runtime["model"])
            )
            return (
                f"current model: {runtime['model']}\nreasoning effort: {runtime.get('reasoningEffort', 'default')}"
                f"\n上下文窗口: {caps.get('contextWindow', '未提供（使用估算值）')} ({src.get('contextWindow', 'fallback')})"
                f"\n模型最大输出: {caps.get('maxOutputTokens', '未提供')} ({src.get('maxOutputTokens', 'fallback')})"
                f"\n基础输出预算: {req_lim} ({output_token_limit_source(runtime, runtime['model'])}，会按剩余上下文缩小)"
            )
        return f"reasoning effort: {runtime.get('reasoningEffort', 'default')}\nallowed levels: {', '.join(caps['reasoningLevels'])}"
    if cmd == "/model" and args in (["list"], ["refresh"]):
        refresh_model_catalog(runtime, force=args == ["refresh"])
        update_context_window(runtime, context_manager)
        src = "API 返回的模型" if runtime.get("_catalogAuthoritative") else "本地配置（未验证可用性）"
        rows = "\n".join(
            f"{'*' if i['id'] == runtime['model'] else ' '} {i['name']} ({i['id']})  [{', '.join(i['reasoningLevels'])}]"
            for i in model_catalog(runtime)
        )
        return f"{runtime.get('catalogError', '')}\n{src}:\n{rows}"
    persist = args[-1] == "--save"
    vals = args[:-1] if persist else args
    if len(vals) != 1 or vals[0].startswith("--") or (cmd == "/model" and vals[0] == "list"):
        return (
            "usage: /model [list | refresh | <model-id> [--save]]"
            if cmd == "/model"
            else "usage: /effort [<level> [--save]]"
        )
    model = vals[0] if cmd == "/model" else runtime["model"]
    effort = (
        vals[0]
        if cmd == "/effort"
        else (runtime.get("reasoningEffort", "default") if model == runtime["model"] else "default")
    )
    try:
        update_session_model_settings(
            runtime=runtime,
            model_adapter=model_adapter,
            model=model,
            effort=effort,
            persist=persist,
            messages=messages,
            context_manager=context_manager,
        )
    except (ValueError, OSError) as error:
        return f"Model settings unchanged: {error}"
    scope = (
        "Saved as defaults (environment variables still take precedence on restart)."
        if persist
        else "Current session only; add --save to save defaults."
    )
    return f"model: {model}\nreasoning effort: {effort}\nApplies to the next turn. {scope}"
