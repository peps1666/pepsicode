"""Context window management for LLM conversations.

Tracks token usage, estimates context window consumption, and provides
auto-compaction to prevent context overflow in long conversations.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from pepsicode.atomic_io import atomic_write_json
from pepsicode.config import PEPSI_CODE_DIR
from pepsicode.context.compaction import (  # noqa: F401 - compatibility exports
    _ERROR_PATTERN,
    _PATH_PATTERN,
    _PROJECTION_KINDS,
    AUTOCOMPACT_THRESHOLD,
    COMPACT_TARGET_RATIO,
    MAX_COMPACTION_ATTEMPTS,
    MAX_ROLLING_ARTIFACT_IDS,
    MAX_ROLLING_SUMMARY_CHARS,
    MIN_MESSAGES_TO_KEEP,
    MINIMUM_COMPACTION_REDUCTION_RATIO,
    PROTECTED_RECENT_GROUPS,
    SYSTEM_PROMPT_RESERVED,
    CompactBoundary,
    CompactCircuitBreaker,
    RecoveryProvider,
    _group_atomic_messages,
    _heuristic_summary,
    _merge_rolling_summary,
    _message_text,
    _projection_kind,
    _render_messages_for_summary,
    context_fingerprint,
    select_compaction_messages,
    summarize_dropped,
    validate_tool_pairs,
)
from pepsicode.context.compaction import (
    _render_orchestration_recovery as _render_recovery,
)
from pepsicode.context.context_artifacts import ARTIFACT_REFERENCE_PATTERN
from pepsicode.context.recovery_state import (  # noqa: F401 - compatibility exports
    _CHECK_COMMANDS,
    _FILE_MUTATORS,
    _TEST_COMMANDS,
    MAX_MODIFIED_FILES,
    RecentFile,
    RecoveryState,
    _verification_command,
)
from pepsicode.context.summarization import SummaryError as SummaryError
from pepsicode.context.summarization import summarize_transcript as summarize_transcript
from pepsicode.context.tokens import (  # noqa: F401 - compatibility exports
    _CJK_PATTERN,
    CHARS_PER_TOKEN,
    DEFAULT_CONTEXT_WINDOWS,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_tokens,
)


def _current_task_control() -> dict[str, Any] | None:
    # An active recording already has session_tree loaded. Consult it here at
    # the compatibility boundary so compaction never imports the session layer.
    session_tree = sys.modules.get("pepsicode.core.session_tree")
    current_session = getattr(session_tree, "current_session", None)
    session = current_session() if current_session is not None else None
    return getattr(session, "task_control", None)


def _render_orchestration_recovery(recovery_provider: RecoveryProvider | None = None) -> str:
    return _render_recovery(_current_task_control if recovery_provider is None else recovery_provider)


@dataclass
class ContextStats:
    """Current context window statistics."""

    total_tokens: int = 0
    context_window: int = 0
    usage_percentage: float = 0.0
    messages_count: int = 0
    system_tokens: int = 0
    conversation_tokens: int = 0
    tool_calls_count: int = 0
    is_near_limit: bool = False
    should_compact: bool = False


@dataclass
class ContextManager:
    """Manages context window tracking and auto-compaction."""

    model: str = "default"
    context_window: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    context_window_is_estimate: bool = False
    output_reserve: int = 0
    compaction_history: list[dict[str, Any]] = field(default_factory=list)
    compact_boundaries: list[CompactBoundary] = field(default_factory=list)
    recovery_state: RecoveryState = field(default_factory=RecoveryState)
    circuit_breaker: CompactCircuitBreaker = field(default_factory=CompactCircuitBreaker)
    protected_recent_groups: int = PROTECTED_RECENT_GROUPS
    last_compaction_changed: bool = False
    last_compaction_error: str = ""
    # Real token counts reported by the provider's API (preferred over the
    # char-heuristic estimate when available).
    actual_input_tokens: int = 0
    actual_output_tokens: int = 0
    # Optional callback used by compact_messages to LLM-summarize old turns.
    # Signature: (transcript_chunk) -> summary_text. None -> marked extractive checkpoint.
    summarizer: Any = None
    # Supplies the current task-control snapshot for recovery evidence.
    recovery_provider: RecoveryProvider | None = field(default=None, repr=False, compare=False)
    # Per-message token estimate cache keyed by id(msg) and validated by object identity.
    _token_cache: dict[int, tuple[Any, Any, Any, Any, int, int]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def __post_init__(self):
        if self.context_window == 0:
            self.context_window = DEFAULT_CONTEXT_WINDOWS.get(self.model, DEFAULT_CONTEXT_WINDOWS["default"])
            self.context_window_is_estimate = self.model not in DEFAULT_CONTEXT_WINDOWS

    def update_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Record real token usage reported by the API for the latest call."""
        if input_tokens > 0:
            self.actual_input_tokens = input_tokens
        if output_tokens > 0:
            self.actual_output_tokens = output_tokens

    def select_branch(self, messages: list[dict[str, Any]], workspace: str, permissions: Any = None) -> None:
        """Start tracking a different route without carrying over its old summary."""
        self.messages = list(messages)
        self.compaction_history.clear()
        self.compact_boundaries.clear()
        self.recovery_state = RecoveryState()
        self.circuit_breaker = CompactCircuitBreaker(
            max_attempts=self.circuit_breaker.max_attempts,
            minimum_reduction_ratio=self.circuit_breaker.minimum_reduction_ratio,
        )
        self.last_compaction_changed = False
        self.last_compaction_error = ""
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0
        self._token_cache.clear()
        self.update_runtime_state(workspace, permissions)

    def _summarize_dropped(self, dropped: list[dict[str, Any]], previous: str = "") -> tuple[str, int, int]:
        return summarize_dropped(dropped, previous, self.summarizer, context_window=self.context_window)

    def update_model(self, model: str) -> None:
        """Update model and adjust context window."""
        self.model = model
        self.context_window = DEFAULT_CONTEXT_WINDOWS.get(model, DEFAULT_CONTEXT_WINDOWS["default"])
        self.context_window_is_estimate = model not in DEFAULT_CONTEXT_WINDOWS
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0

    def add_message(self, message: dict[str, Any]) -> None:
        """Add a message and update tracking."""
        self.messages.append(message)

    def update_runtime_state(self, workspace: str, permissions: Any | None = None) -> None:
        """Capture the small amount of runtime state needed after compaction."""
        self.recovery_state.workspace = workspace
        if permissions is None:
            return
        mode = getattr(permissions, "mode", None)
        self.recovery_state.permission_mode = str(getattr(mode, "value", mode or "default"))
        self.recovery_state.active_plan_path = (
            getattr(permissions, "plan_file_path", None) if bool(getattr(permissions, "is_plan_mode", False)) else None
        )

    def observe_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        output: str,
        ok: bool,
        *,
        status: str | None = None,
    ) -> None:
        """Update durable recovery hints from a completed tool call."""

        self.recovery_state.observe_tool_result(tool_name, arguments, output, ok, status=status)

    def _estimate_message_tokens_cached(self, msg: dict[str, Any]) -> int:
        key = id(msg)
        role = msg.get("role")
        content = msg.get("content")
        tool_input = msg.get("input")
        blocks = msg.get("blocks")
        images_len = len(msg.get("images", ()))
        cached = self._token_cache.get(key)
        if (
            cached is not None
            and cached[0] == role
            and cached[1] is content
            and cached[2] is tool_input
            and cached[3] is blocks
            and cached[4] == images_len
        ):
            return cached[5]
        tokens = estimate_message_tokens(msg)
        if len(self._token_cache) >= 2048:
            self._token_cache.clear()
        self._token_cache[key] = (role, content, tool_input, blocks, images_len, tokens)
        return tokens

    def get_stats(self) -> ContextStats:
        """Calculate current context statistics."""
        if not self.messages:
            return ContextStats(
                context_window=self.context_window,
            )

        # Count tokens (with O(1) identity-validated cache for unchanged messages)
        system_tokens = 0
        conversation_tokens = 0
        tool_calls = 0

        for msg in self.messages:
            msg_tokens = self._estimate_message_tokens_cached(msg)
            if msg.get("role") == "system":
                system_tokens += msg_tokens
            else:
                conversation_tokens += msg_tokens

            if msg.get("role") == "assistant_tool_call":
                tool_calls += 1

        total_tokens = system_tokens + conversation_tokens
        # Prefer the provider's real input-token count when we have one - it
        # reflects exactly what the model saw last call, including tool schemas
        # the heuristic ignores.
        if self.actual_input_tokens > 0:
            total_tokens = max(total_tokens, self.actual_input_tokens + self.actual_output_tokens)
        usage_pct = (total_tokens / self.context_window * 100) if self.context_window > 0 else 0

        is_near_limit = usage_pct >= 80  # Warning at 80%
        should_compact = total_tokens >= self.compaction_ceiling()

        return ContextStats(
            total_tokens=total_tokens,
            context_window=self.context_window,
            usage_percentage=usage_pct,
            messages_count=len(self.messages),
            system_tokens=system_tokens,
            conversation_tokens=conversation_tokens,
            tool_calls_count=tool_calls,
            is_near_limit=is_near_limit,
            should_compact=should_compact,
        )

    def compaction_ceiling(self) -> int:
        """Leave bounded room for output and estimation error, even mid-turn."""
        reserve = min(self.output_reserve, self.context_window // 4)
        if self.context_window >= 32_000:
            reserve = max(reserve, min(16_384, int(self.context_window * 0.12)))
        if reserve <= 0:
            return int(self.context_window * AUTOCOMPACT_THRESHOLD)
        return min(int(self.context_window * AUTOCOMPACT_THRESHOLD), int(self.context_window * 0.99) - reserve)

    def should_auto_compact(self) -> bool:
        """Check if auto-compaction should trigger."""
        stats = self.get_stats()
        return stats.should_compact

    def compact_messages(self, force: bool = False) -> list[dict[str, Any]]:
        """Compact old atomic turns while protecting recent working state."""
        self.last_compaction_changed = False
        self.last_compaction_error = ""
        stats = self.get_stats()
        if not force and not stats.should_compact:
            return self.messages

        fingerprint = context_fingerprint(self.messages)
        before_estimated = estimate_messages_tokens(self.messages)
        if not self.circuit_breaker.can_attempt(fingerprint):
            self.last_compaction_error = self.circuit_breaker.blocked_reason
            return self.messages

        target_tokens = min(int(self.context_window * COMPACT_TARGET_RATIO), int(self.compaction_ceiling() * 0.8))
        (
            system_messages,
            prior_markers,
            filtered,
            dropped,
            protected_tail_count,
            retained_messages,
            expired_projections,
        ) = select_compaction_messages(self.messages, target_tokens, self.protected_recent_groups)

        if not dropped:
            if expired_projections and not validate_tool_pairs(retained_messages):
                self._accept_compaction(
                    retained_messages, stats, fingerprint, before_estimated, "projection-pruning", 0
                )
                return self.messages
            self.last_compaction_error = "no eligible atomic message groups could be removed"
            self.circuit_breaker.record(
                fingerprint=fingerprint,
                before_tokens=before_estimated,
                after_tokens=before_estimated,
                accepted=False,
            )
            return self.messages

        previous_summary = self.compact_boundaries[-1].summary if self.compact_boundaries else ""
        if not previous_summary and prior_markers:
            previous_summary = _message_text(prior_markers[-1])
        try:
            summary_text, summary_calls, summary_chunks = self._summarize_dropped(dropped, previous_summary)
        except SummaryError as error:
            self.last_compaction_error = str(error)
            self.circuit_breaker.record(
                fingerprint=fingerprint, before_tokens=before_estimated, after_tokens=before_estimated, accepted=False
            )
            return self.messages
        warning = "" if self.summarizer is not None else "Extractive checkpoint only: semantic summarizer unavailable"
        current_artifact_ids = {
            artifact_id
            for message in dropped
            for artifact_id in ARTIFACT_REFERENCE_PATTERN.findall(_message_text(message))
        }
        previous_artifact_ids = set(self.compact_boundaries[-1].artifact_ids) if self.compact_boundaries else set()
        artifact_ids = sorted(previous_artifact_ids | current_artifact_ids)[-MAX_ROLLING_ARTIFACT_IDS:]
        marker_body = (
            f"[Context compacted at {time.strftime('%H:%M:%S')}. "
            f"Previous {len(dropped)} messages summarized. "
            f"Token usage reduced from {stats.usage_percentage:.0f}% to "
            f"{estimate_messages_tokens(filtered) / self.context_window * 100:.0f}%]"
        )
        if summary_text:
            marker_body += "\n\nSummary of earlier work:\n" + summary_text
        if warning:
            marker_body += "\n\nWARNING: " + warning
        marker_body += "\n\n" + self.recovery_state.render()
        orch_recovery = _render_orchestration_recovery(self.recovery_provider)
        if orch_recovery:
            marker_body += "\n\n" + orch_recovery
        if artifact_ids:
            marker_body += "\n- Recoverable context artifacts: " + ", ".join(artifact_ids)
        compaction_marker = {"role": "system", "content": marker_body, "_compaction_marker": True}
        compacted = system_messages + [compaction_marker] + filtered
        pairing_issues = validate_tool_pairs(compacted)
        after_estimated = estimate_messages_tokens(compacted)
        reduction_ratio = (before_estimated - after_estimated) / max(1, before_estimated)
        if pairing_issues or reduction_ratio < self.circuit_breaker.minimum_reduction_ratio:
            reason = (
                "; ".join(pairing_issues)
                if pairing_issues
                else f"estimated reduction {reduction_ratio:.1%} is below the safety threshold"
            )
            self.last_compaction_error = reason
            self.circuit_breaker.record(
                fingerprint=fingerprint,
                before_tokens=before_estimated,
                after_tokens=after_estimated,
                accepted=False,
            )
            return self.messages

        now = time.time()
        method = "model" if self.summarizer is not None else "extractive"
        boundary = CompactBoundary(
            version=1,
            summary=summary_text,
            compacted_message_count=len(dropped) + expired_projections,
            before_tokens=stats.total_tokens,
            after_tokens=after_estimated,
            protected_tail_count=protected_tail_count,
            artifact_ids=artifact_ids,
            created_at=now,
            summary_method=method,
            summary_calls=summary_calls,
            summary_chunks=summary_chunks,
            warning=warning,
        )
        self._accept_compaction(compacted, stats, fingerprint, before_estimated, method, summary_calls)
        self.compact_boundaries.append(boundary)
        self.compact_boundaries = self.compact_boundaries[-10:]
        return compacted

    def _accept_compaction(
        self,
        compacted: list[dict[str, Any]],
        stats: ContextStats,
        fingerprint: str,
        before_estimated: int,
        method: str,
        summary_calls: int,
    ) -> None:
        from pepsicode.execution.runtime import current_scope

        scope = current_scope()
        if scope:
            scope.record(
                "context/compacted",
                before=self.messages,
                after=compacted,
                summary_method=method,
                summary_calls=summary_calls,
            )
        after_estimated = estimate_messages_tokens(compacted)
        self.compaction_history.append(
            {
                "timestamp": time.time(),
                "before_tokens": stats.total_tokens,
                "after_tokens": after_estimated,
                "messages_removed": max(0, stats.messages_count - len(compacted)),
            }
        )
        self.messages = compacted
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0
        self.last_compaction_changed = True
        self.circuit_breaker.record(
            fingerprint=fingerprint,
            before_tokens=before_estimated,
            after_tokens=after_estimated,
            accepted=True,
        )

    def get_context_summary(self) -> str:
        """Get a human-readable context usage summary."""
        stats = self.get_stats()

        if stats.messages_count == 0:
            return "Context: empty"

        status = "OK"
        if stats.is_near_limit:
            status = "WARN"
        if stats.should_compact:
            status = "FULL"

        summary = (
            f"Context: {status} {stats.usage_percentage:.0f}% "
            f"({stats.total_tokens:,}/{stats.context_window:,} tokens, "
            f"{stats.messages_count} msgs, {stats.tool_calls_count} tools)"
        )
        if self.last_compaction_error:
            summary += f"; compaction skipped: {self.last_compaction_error}"
        elif self.compact_boundaries and self.compact_boundaries[-1].warning:
            summary += "; " + self.compact_boundaries[-1].warning
        return summary

    def format_context_details(self) -> str:
        """Get detailed context information for /context command."""
        stats = self.get_stats()

        lines = [
            "Context Window Usage",
            "=" * 50,
            f"Model: {self.model}",
            f"Context window: {stats.context_window:,} tokens",
            "",
            f"Total tokens: {stats.total_tokens:,}",
            f"Usage: {stats.usage_percentage:.1f}%",
            f"Messages: {stats.messages_count}",
            f"Tool calls: {stats.tool_calls_count}",
            "",
        ]

        if stats.should_compact:
            lines.append("WARNING: Context is near capacity!")
            lines.append("Auto-compaction will trigger soon.")
            lines.append("")

        if self.compaction_history:
            lines.append("Compaction History:")
            for comp in self.compaction_history[-3:]:  # Last 3
                ts = time.strftime("%H:%M:%S", time.localtime(comp["timestamp"]))
                lines.append(
                    f"  {ts}: {comp['messages_removed']} messages removed, "
                    f"{comp['before_tokens']:,} -> {comp['after_tokens']:,} tokens"
                )

        if self.compact_boundaries:
            latest = self.compact_boundaries[-1]
            lines.append("")
            lines.append(
                f"Latest boundary: {latest.compacted_message_count} messages summarized, "
                f"{latest.protected_tail_count} recent messages protected, "
                f"{len(latest.artifact_ids)} artifact reference(s)"
            )
        if self.last_compaction_error:
            lines.append(f"Last compaction skipped: {self.last_compaction_error}")
        if self.compact_boundaries and self.compact_boundaries[-1].warning:
            lines.append(self.compact_boundaries[-1].warning)

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def save_context_state(manager: ContextManager) -> None:
    """Save context manager state to disk."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)

    state = {
        "model": manager.model,
        "context_window": manager.context_window,
        "context_window_is_estimate": manager.context_window_is_estimate,
        "messages": manager.messages,
        "compaction_history": manager.compaction_history[-10:],  # Keep last 10
        "compact_boundaries": [item.to_dict() for item in manager.compact_boundaries[-10:]],
        "recovery_state": manager.recovery_state.to_dict(),
        "circuit_breaker": manager.circuit_breaker.to_dict(),
    }

    atomic_write_json(state_path, state, trailing_newline=False, fsync=True)


def load_context_state() -> ContextManager | None:
    """Load context manager state from disk."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    if not state_path.exists():
        return None

    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        return ContextManager(
            model=state.get("model", "default"),
            context_window=state.get("context_window", 0),
            context_window_is_estimate=state.get("context_window_is_estimate", True),
            messages=state.get("messages", []),
            compaction_history=state.get("compaction_history", []),
            compact_boundaries=[
                CompactBoundary.from_dict(item)
                for item in state.get("compact_boundaries", [])
                if isinstance(item, dict)
            ],
            recovery_state=RecoveryState.from_dict(state.get("recovery_state")),
            circuit_breaker=CompactCircuitBreaker.from_dict(state.get("circuit_breaker")),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def clear_context_state() -> None:
    """Clear saved context state."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    if state_path.exists():
        state_path.unlink()
