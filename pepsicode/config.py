from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from typing import Any

from pepsicode.atomic_io import atomic_write_json
from pepsicode.llm.providers import configure_providers

PEPSI_CODE_DIR = Path.home() / ".pepsi-code"
PEPSI_CODE_SETTINGS_PATH = PEPSI_CODE_DIR / "settings.json"
PEPSI_CODE_HISTORY_PATH = PEPSI_CODE_DIR / "history.json"
PEPSI_CODE_PERMISSIONS_PATH = PEPSI_CODE_DIR / "permissions.json"
PEPSI_CODE_MCP_PATH = PEPSI_CODE_DIR / "mcp.json"
PEPSI_CODE_MCP_TOKENS_PATH = PEPSI_CODE_DIR / "mcp-tokens.json"
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


def _is_finite_num(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _parse_pos_int(raw: Any, default: int | None = None) -> int | None:
    if raw is not None:
        try:
            if (parsed := int(raw)) > 0:
                return parsed
        except (TypeError, ValueError):
            pass
    return default


def project_mcp_path(cwd: str | Path | None = None) -> Path:
    return Path(cwd or Path.cwd()) / ".mcp.json"


def _read_json_file(file_path: Path) -> dict[str, Any]:
    if not file_path.exists():
        return {}
    return json.loads(file_path.read_text(encoding="utf-8"))


def read_settings_file(file_path: Path) -> dict[str, Any]:
    return _read_json_file(file_path)


def read_mcp_config_file(file_path: Path) -> dict[str, Any]:
    parsed = _read_json_file(file_path)
    mcp_servers = parsed.get("mcpServers", {}) if isinstance(parsed, dict) else {}
    return mcp_servers if isinstance(mcp_servers, dict) else {}


def merge_settings(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged_mcp = dict(base.get("mcpServers", {}))
    for name, server in override.get("mcpServers", {}).items():
        prev = merged_mcp.get(name, {})
        merged_mcp[name] = {**prev, **server, "env": {**dict(prev.get("env", {})), **dict(server.get("env", {}))}}
    return {
        **base,
        **override,
        "env": {**dict(base.get("env", {})), **dict(override.get("env", {}))},
        "mcpServers": merged_mcp,
    }


def load_effective_settings(cwd: str | Path | None = None) -> dict[str, Any]:
    claude_settings = read_settings_file(CLAUDE_SETTINGS_PATH)
    mini_code_settings = read_settings_file(PEPSI_CODE_SETTINGS_PATH)
    effective = merge_settings(
        merge_settings(
            merge_settings(claude_settings, {"mcpServers": read_mcp_config_file(PEPSI_CODE_MCP_PATH)}),
            {"mcpServers": read_mcp_config_file(project_mcp_path(cwd))},
        ),
        mini_code_settings,
    )
    if mini_code_settings.get("model"):
        effective["_modelSource"] = str(PEPSI_CODE_SETTINGS_PATH)
    elif claude_settings.get("model"):
        effective["_modelSource"] = str(CLAUDE_SETTINGS_PATH)
    if "providers" in mini_code_settings:
        for key in ("model", "reasoningEffort", "fallbackModel", "models", "modelsUrl", "maxOutputTokens"):
            if key not in mini_code_settings:
                effective.pop(key, None)
    return effective


def save_mini_code_settings(updates: dict[str, Any]) -> None:
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        PEPSI_CODE_SETTINGS_PATH,
        merge_settings(read_settings_file(PEPSI_CODE_SETTINGS_PATH), updates),
        ensure_ascii=True,
    )


def validate_service_settings(raw: Any) -> dict[str, Any]:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise ValueError("service must be an object")
    port = raw.get("port", 0)
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("service.port must be an integer between 0 and 65535")
    connectors_raw = raw.get("connectors", {})
    if not isinstance(connectors_raw, dict):
        raise ValueError("service.connectors must be an object")
    connectors: dict[str, Any] = {}
    for name, settings in connectors_raw.items():
        if name != "github":
            raise ValueError(f"service.connectors.{name} is not a supported connector")
        if not isinstance(settings, dict):
            raise ValueError(f"service.connectors.{name} must be an object")
        enabled = settings.get("enabled", False)
        if type(enabled) is not bool:
            raise ValueError(f"service.connectors.{name}.enabled must be a boolean")
        entry: dict[str, Any] = {"enabled": enabled}
        if enabled:
            repository = settings.get("repository")
            if not isinstance(repository, str) or "/" not in repository:
                raise ValueError(f"service.connectors.{name}.repository must be 'owner/name'")
            poll_interval = settings.get("pollIntervalSeconds", 60)
            if not _is_finite_num(poll_interval) or poll_interval < 5:
                raise ValueError(f"service.connectors.{name}.pollIntervalSeconds must be a number >= 5")
            token_env = settings.get("tokenEnv", "GITHUB_TOKEN")
            if not isinstance(token_env, str) or not token_env.strip():
                raise ValueError(f"service.connectors.{name}.tokenEnv must be a non-empty string")
            entry.update(repository=repository, pollIntervalSeconds=poll_interval, tokenEnv=token_env)
        connectors[name] = entry
    return {"port": port, "connectors": connectors}


def validate_orchestration_settings(orchestration: Any, request_limit: int) -> dict[str, Any]:
    if not isinstance(orchestration, dict) or type(orchestration.get("enabled", False)) is not bool:
        raise ValueError("orchestration.enabled must be a boolean")
    execution_mode = orchestration.get("executionMode", "interactive")
    if execution_mode not in {"interactive", "service"}:
        raise ValueError("orchestration.executionMode must be interactive or service")
    worker_isolation = orchestration.get("workerIsolation", "shared")
    if worker_isolation not in ("shared", "workspace", "hardened"):
        raise ValueError("orchestration.workerIsolation must be shared, workspace, or hardened")
    max_repair_attempts = orchestration.get("maxRepairAttempts", 2)
    if type(max_repair_attempts) is not int or not 0 <= max_repair_attempts <= 5:
        raise ValueError("orchestration.maxRepairAttempts must be an integer between 0 and 5")

    def _int_opt(name: str, default: int, *, min_val: int) -> int:
        value = orchestration.get(name, default)
        if type(value) is not int or value < min_val:
            kind = "positive" if min_val == 1 else "non-negative"
            raise ValueError(f"orchestration.{name} must be a {kind} integer")
        return value

    def _ms_opt(name: str, default: int) -> int | float:
        value = orchestration.get(name, default)
        if not _is_finite_num(value) or value < 0:
            raise ValueError(f"orchestration.{name} must be a non-negative finite number of milliseconds")
        return value

    max_concurrent = _int_opt("maxConcurrentWorkers", 3, min_val=1)
    max_total_active = (
        _int_opt("maxTotalActiveWorkers", max_concurrent, min_val=1)
        if orchestration.get("maxTotalActiveWorkers") is not None
        else None
    )
    event_debounce_ms = _ms_opt("eventDebounceMs", 250)
    event_max_delay_ms = _ms_opt("eventMaxDelayMs", 1000)
    if event_max_delay_ms < event_debounce_ms:
        raise ValueError("orchestration.eventMaxDelayMs must be >= orchestration.eventDebounceMs")
    coordinator_reserve = _int_opt("coordinatorReserveRequests", 2, min_val=0)
    env_retention = (
        _int_opt("environmentRetentionSeconds", 3600, min_val=0)
        if orchestration.get("environmentRetentionSeconds") is not None
        else None
    )
    worker_timeout = orchestration.get("workerTimeoutSeconds", 300)
    if not _is_finite_num(worker_timeout) or worker_timeout <= 0:
        raise ValueError("orchestration.workerTimeoutSeconds must be a positive finite duration in seconds")
    if orchestration.get("enabled", False) and coordinator_reserve >= request_limit:
        raise ValueError("orchestration.coordinatorReserveRequests must be less than modelRequestLimit")
    result: dict[str, Any] = {
        "enabled": orchestration.get("enabled", False),
        "executionMode": execution_mode,
        "workerIsolation": worker_isolation,
        "maxRepairAttempts": max_repair_attempts,
        "maxConcurrentWorkers": max_concurrent,
        "maxQueuedWorkItems": _int_opt("maxQueuedWorkItems", 32, min_val=1),
        "maxActiveWorkItemsPerRun": _int_opt("maxActiveWorkItemsPerRun", 32, min_val=1),
        "maxAutoRetries": _int_opt("maxAutoRetries", 1, min_val=0),
        "maxCoordinatorActivations": _int_opt("maxCoordinatorActivations", 20, min_val=1),
        "eventBatchLimit": _int_opt("eventBatchLimit", 8, min_val=1),
        "eventContextChars": _int_opt("eventContextChars", 12_000, min_val=1),
        "eventDebounceMs": event_debounce_ms,
        "eventMaxDelayMs": event_max_delay_ms,
        "coordinatorReserveRequests": coordinator_reserve,
        "workerTimeoutSeconds": worker_timeout,
    }
    if max_total_active is not None:
        result["maxTotalActiveWorkers"] = max_total_active
    if env_retention is not None:
        result["environmentRetentionSeconds"] = env_retention
    return result


def load_runtime_config(cwd: str | Path | None = None) -> dict[str, Any]:
    effective = load_effective_settings(cwd)
    env = {**dict(effective.get("env", {})), **os.environ}
    model = os.environ.get("PEPSI_CODE_MODEL") or effective.get("model") or str(env.get("ANTHROPIC_MODEL", "")).strip()
    max_output_tokens = _parse_pos_int(
        os.environ.get("PEPSI_CODE_MAX_OUTPUT_TOKENS")
        or effective.get("maxOutputTokens")
        or env.get("PEPSI_CODE_MAX_OUTPUT_TOKENS")
    )
    fallback_model = (
        os.environ.get("PEPSI_CODE_FALLBACK_MODEL")
        or effective.get("fallbackModel")
        or str(env.get("ANTHROPIC_FALLBACK_MODEL", "")).strip()
        or None
    )
    raw_budget = os.environ.get("PEPSI_CODE_BUDGET_LIMIT") or effective.get("budgetLimitUsd")
    try:
        budget_limit_usd = float(raw_budget) if raw_budget is not None else None
    except (TypeError, ValueError):
        budget_limit_usd = None
    max_iterations = _parse_pos_int(
        os.environ.get("PEPSI_CODE_MAX_ITERATIONS") or effective.get("maxIterations"), default=3
    )
    verifier_enabled = _truthy(os.environ.get("PEPSI_CODE_VERIFIER_ENABLED") or effective.get("verifierEnabled"))
    reasoning_effort = os.environ.get("PEPSI_CODE_REASONING_EFFORT") or effective.get("reasoningEffort", "default")
    models = effective.get("models", [])
    if not isinstance(models, list) or any(
        not isinstance(item, (str, dict)) or (isinstance(item, dict) and not isinstance(item.get("id"), str))
        for item in models
    ):
        raise ValueError("models must be a list of model IDs or objects with an id")
    if not isinstance(reasoning_effort, str) or not reasoning_effort or any(c.isspace() for c in reasoning_effort):
        raise ValueError("reasoningEffort must be a non-empty API effort level")

    request_limit = effective.get("modelRequestLimit", 200)
    if isinstance(request_limit, bool) or not isinstance(request_limit, int) or request_limit < 1:
        raise ValueError("modelRequestLimit must be a positive integer")
    subagent_limit = effective.get("subagentRequestLimit")
    if subagent_limit is not None and (
        isinstance(subagent_limit, bool) or not isinstance(subagent_limit, int) or subagent_limit < 1
    ):
        raise ValueError("subagentRequestLimit must be a positive integer")
    task_timeout = effective.get("taskTimeout")
    if task_timeout is not None and (not _is_finite_num(task_timeout) or task_timeout <= 0):
        raise ValueError("taskTimeout must be a positive finite duration in seconds")
    sandbox_mode = effective.get("processSandboxMode", "danger-full-access")
    if sandbox_mode not in {"danger-full-access", "workspace-write", "read-only"}:
        raise ValueError("processSandboxMode must be danger-full-access, workspace-write, or read-only")

    runtime: dict[str, Any] = {
        "model": model,
        "modelSource": (
            "环境变量 PEPSI_CODE_MODEL"
            if os.environ.get("PEPSI_CODE_MODEL")
            else effective.get("_modelSource", "settings.json")
            if effective.get("model")
            else "ANTHROPIC_MODEL"
        ),
        "reasoningEffort": reasoning_effort,
        "models": models,
        "modelsUrl": effective.get("modelsUrl"),
        "fallbackModel": fallback_model,
        "baseUrl": str(env.get("ANTHROPIC_BASE_URL", "")).strip() or "https://api.anthropic.com",
        "authToken": str(env.get("ANTHROPIC_AUTH_TOKEN", "")).strip() or None,
        "apiKey": str(env.get("ANTHROPIC_API_KEY", "")).strip() or None,
        "maxOutputTokens": max_output_tokens,
        "governance": bool(effective.get("governance", False)),
        "mcpServers": effective.get("mcpServers", {}),
        "budgetLimitUsd": budget_limit_usd,
        "modelRequestLimit": request_limit,
        "orchestration": validate_orchestration_settings(effective.get("orchestration", {}), request_limit),
        "service": validate_service_settings(effective.get("service", {})),
        **({"subagentRequestLimit": subagent_limit} if subagent_limit is not None else {}),
        "repeatToolThresholds": effective.get("repeatToolThresholds", [3, 5, 8]),
        "taskTimeout": task_timeout,
        "processSandboxMode": sandbox_mode,
        "maxIterations": max_iterations,
        "verifierEnabled": verifier_enabled,
        "verificationMode": effective.get(
            "verificationMode", "always" if verifier_enabled else "off" if "verifierEnabled" in effective else "auto"
        ),
        "verificationCommands": effective.get("verificationCommands"),
        "verificationPreparationCommands": effective.get("verificationPreparationCommands"),
        "verificationInputs": effective.get("verificationInputs", []),
        "modelRecoveryLimit": effective.get("modelRecoveryLimit", 1),
        "verificationDiscovery": effective.get("verificationDiscovery"),
        "verificationNoProgressLimit": effective.get("verificationNoProgressLimit", 2),
        "verificationTimeout": effective.get("verificationTimeout", 120),
        "toolDiscoveryEnabled": effective.get("toolDiscoveryEnabled", True),
        "toolLoading": effective.get("toolLoading", "auto"),
        "toolCoreTools": effective.get("toolCoreTools"),
        "toolSearchAliases": effective.get("toolSearchAliases"),
        "promptCaching": effective.get("promptCaching", False),
        "languageServers": effective.get("languageServers", {}),
        "sourceSummary": f"config: {PEPSI_CODE_SETTINGS_PATH} > {CLAUDE_SETTINGS_PATH} > process.env",
    }
    configure_providers(runtime, effective, env)
    if not runtime["model"] and not runtime.get("_providerRuntimes"):
        raise RuntimeError("No model configured. Set ~/.pepsi-code/settings.json or ANTHROPIC_MODEL.")
    if not runtime.get("authToken") and not runtime.get("apiKey"):
        raise RuntimeError("No auth configured. Configure the selected provider's API Key.")
    return runtime


def get_mcp_config_path(scope: str, cwd: str | Path | None = None) -> Path:
    return project_mcp_path(cwd) if scope == "project" else PEPSI_CODE_MCP_PATH


def load_scoped_mcp_servers(scope: str, cwd: str | Path | None = None) -> dict[str, Any]:
    return read_mcp_config_file(get_mcp_config_path(scope, cwd))


def save_scoped_mcp_servers(scope: str, servers: dict[str, Any], cwd: str | Path | None = None) -> None:
    target = get_mcp_config_path(scope, cwd)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, {"mcpServers": servers}, ensure_ascii=True)


def read_mcp_tokens() -> dict[str, str]:
    if not PEPSI_CODE_MCP_TOKENS_PATH.exists():
        return {}
    try:
        parsed = json.loads(PEPSI_CODE_MCP_TOKENS_PATH.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_mcp_tokens(tokens: dict[str, str]) -> None:
    PEPSI_CODE_MCP_TOKENS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(PEPSI_CODE_MCP_TOKENS_PATH, tokens, ensure_ascii=True)


def validate_config(cwd: str | Path | None = None) -> tuple[bool, list[str]]:
    try:
        config = load_runtime_config(cwd)
        errors = [
            f"MCP server '{name}' has neither command nor url configured"
            for name, server in config.get("mcpServers", {}).items()
            if not server.get("command") and not server.get("url")
        ]
        return not errors, errors
    except RuntimeError as e:
        msg = str(e)
        if "No model configured" in msg:
            return False, [
                f"Error: {msg}\n\nHow to fix:\n"
                "  1. Set a model ID returned by your provider's /models endpoint\n"
                "  2. Or edit ~/.pepsi-code/settings.json:\n"
                '     {"model": "<provider-model-id>"}\n'
            ]
        if "No auth configured" in msg:
            return False, [
                f"Error: {msg}\n\nHow to fix:\n"
                "  1. Set API key: export ANTHROPIC_API_KEY=<your-provider-key>\n"
                "  2. Or edit ~/.pepsi-code/settings.json:\n"
                '     {"env": {"ANTHROPIC_API_KEY": "<your-provider-key>"}}\n'
            ]
        return False, [msg]
    except Exception as e:
        return False, [f"Unexpected error: {e}"]


def format_config_diagnostic(cwd: str | Path | None = None) -> str:
    is_valid, messages = validate_config(cwd)
    lines = ["Configuration Diagnostics", "=" * 40, ""]
    if is_valid:
        lines.append("Status: OK")
        if messages:
            lines.extend(["", "Warnings:", *(f"  ⚠️  {msg}" for msg in messages)])
    else:
        lines.extend(["Status: ERRORS", "", "Errors:", *(f"  ❌ {msg}" for msg in messages)])
    try:
        config = load_runtime_config(cwd)
        auth = (
            "ANTHROPIC_AUTH_TOKEN"
            if config.get("authToken")
            else "ANTHROPIC_API_KEY"
            if config.get("apiKey")
            else "not set"
        )
        lines.extend(
            [
                "",
                "Current Configuration",
                "-" * 40,
                f"  Model: {config.get('model', 'not set')}",
                f"  Base URL: {config.get('baseUrl', 'not set')}",
                f"  Auth: {auth}",
                f"  MCP Servers: {len(config.get('mcpServers', {}))}",
            ]
        )
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        logging.getLogger(__name__).debug("Configuration summary unavailable (%s)", type(error).__name__)
    return "\n".join(lines)
