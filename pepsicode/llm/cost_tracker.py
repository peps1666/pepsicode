"""Cost and usage tracking for API calls."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


class BudgetExceededError(Exception):
    def __init__(self, limit: float, spent: float) -> None:
        super().__init__(f"Budget exceeded: ${spent:.4f} >= ${limit:.4f}")
        self.limit = limit
        self.spent = spent


MODEL_PRICING = {
    "claude-sonnet-4-20250514": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
    "claude-opus-4-20250514": {"input": 15.0, "output": 75.0, "cache_read": 1.50, "cache_write": 18.75},
    "claude-haiku-3-20240307": {"input": 0.25, "output": 1.25, "cache_read": 0.03, "cache_write": 0.30},
    "gpt-4o": {"input": 2.50, "output": 10.0, "cache_read": 1.25, "cache_write": 2.50},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60, "cache_read": 0.08, "cache_write": 0.15},
    "gpt-4-turbo": {"input": 10.0, "output": 30.0, "cache_read": 5.0, "cache_write": 10.0},
    "default": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
}


@dataclass
class ModelUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    call_count: int = 0
    error_count: int = 0
    total_duration_ms: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def avg_duration_ms(self) -> float:
        return self.total_duration_ms / self.call_count if self.call_count else 0.0


@dataclass
class CostTracker:
    total_cost_usd: float = 0.0
    total_api_duration_ms: int = 0
    total_lines_added: int = 0
    total_lines_removed: int = 0
    total_lines_modified: int = 0
    model_usage: dict[str, ModelUsage] = field(default_factory=dict)
    session_start: float = field(default_factory=time.time)
    last_updated: float = field(default_factory=time.time)

    def add_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        duration_ms: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> float:
        pricing = MODEL_PRICING.get(model, MODEL_PRICING["default"])
        cost = (
            input_tokens * pricing["input"]
            + output_tokens * pricing["output"]
            + cache_read_tokens * pricing["cache_read"]
            + cache_write_tokens * pricing["cache_write"]
        ) / 1_000_000
        usage = self.model_usage.setdefault(model, ModelUsage())
        usage.input_tokens += input_tokens
        usage.output_tokens += output_tokens
        usage.cache_read_tokens += cache_read_tokens
        usage.cache_write_tokens += cache_write_tokens
        usage.cost_usd += cost
        usage.call_count += 1
        usage.total_duration_ms += duration_ms
        self.total_cost_usd += cost
        self.total_api_duration_ms += duration_ms
        self.last_updated = time.time()
        return cost

    def get_model_usage(self, model: str) -> ModelUsage:
        return self.model_usage.get(model, ModelUsage())

    def get_total_tokens(self) -> int:
        return sum(u.total_tokens for u in self.model_usage.values())

    def get_total_calls(self) -> int:
        return sum(u.call_count for u in self.model_usage.values())

    def get_total_errors(self) -> int:
        return sum(u.error_count for u in self.model_usage.values())

    def format_cost_report(self, detailed: bool = False) -> str:
        lines = [
            "Cost & Usage Report",
            "=" * 60,
            "",
            "Summary:",
            f"  Total cost: ${self.total_cost_usd:.4f}",
            f"  Total API calls: {self.get_total_calls()}",
            f"  Total API errors: {self.get_total_errors()}",
            f"  Total tokens: {self.get_total_tokens():,}",
            f"  Total API duration: {self.total_api_duration_ms / 1000:.1f}s",
            "",
            "Code Changes:",
            f"  Lines added: {self.total_lines_added:,}",
            f"  Lines removed: {self.total_lines_removed:,}",
            f"  Total modified: {self.total_lines_modified:,}",
        ]
        if detailed and self.model_usage:
            lines.extend(["", "Per-Model Breakdown:", "-" * 60])
            for model, usage in self.model_usage.items():
                lines.extend(
                    [
                        "",
                        f"  {model}:",
                        f"    Cost: ${usage.cost_usd:.4f}",
                        f"    Calls: {usage.call_count}",
                        f"    Errors: {usage.error_count}",
                        f"    Tokens: {usage.total_tokens:,}",
                        f"      Input: {usage.input_tokens:,}",
                        f"      Output: {usage.output_tokens:,}",
                        f"      Cache read: {usage.cache_read_tokens:,}",
                        f"      Cache write: {usage.cache_write_tokens:,}",
                        f"    Avg duration: {usage.avg_duration_ms:.0f}ms",
                    ]
                )
        minutes = (time.time() - self.session_start) / 60
        lines.extend(
            [
                "",
                "-" * 60,
                f"Session duration: {minutes:.1f} minutes",
                f"Cost per minute: ${self.total_cost_usd / max(1, minutes):.4f}",
            ]
        )
        return "\n".join(lines)
