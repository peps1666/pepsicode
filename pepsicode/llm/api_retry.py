"""API retry and exponential backoff for model adapters."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_RETRIES = 3
BASE_BACKOFF = 1.0
MAX_BACKOFF = 60.0
JITTER_FACTOR = 0.5
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class APIRetryExhaustedError(Exception):
    def __init__(self, message: str, attempts: int, last_error: Exception | None = None):
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class HTTPError(Exception):
    def __init__(self, message: str, status_code: int, retry_after: float | None = None, response: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.response = response


@dataclass
class RetryState:
    attempts: int = 0
    max_attempts: int = MAX_RETRIES
    total_wait_time: float = 0.0
    last_error: str | None = None
    succeeded: bool = False


def exponential_delay(base: float, attempt: int) -> float:
    return base * (2**attempt)


def parse_retry_after_ms(retry_after: str | None) -> int | None:
    if not retry_after:
        return None
    try:
        seconds = float(retry_after)
        if seconds >= 0:
            return int(seconds * 1000)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        return max(0, int((parsedate_to_datetime(retry_after).timestamp() - time.time()) * 1000))
    except (ValueError, TypeError):
        return None


def calculate_backoff(
    attempt: int,
    retry_after: float | None = None,
    base: float = BASE_BACKOFF,
    max_wait: float = MAX_BACKOFF,
    jitter: float = JITTER_FACTOR,
) -> float:
    if retry_after is not None and retry_after > 0:
        return min(retry_after, max_wait)
    backoff = exponential_delay(base, attempt)
    jitter_range = backoff * jitter
    return float(max(0.1, min(backoff + random.uniform(-jitter_range, jitter_range), max_wait)))


def retry_with_backoff(
    func: Callable,
    *args: Any,
    max_retries: int = MAX_RETRIES,
    base_backoff: float = BASE_BACKOFF,
    max_backoff: float = MAX_BACKOFF,
    retryable_errors: set[int] = RETRYABLE_STATUS,
    on_retry: Callable[[RetryState], None] | None = None,
    **kwargs: Any,
) -> Any:
    state = RetryState(max_attempts=max_retries)
    for attempt in range(max_retries + 1):
        try:
            result = func(*args, **kwargs)
            state.succeeded = True
            state.attempts = attempt + 1
            return result
        except HTTPError as e:
            if getattr(e, "status_code", None) not in retryable_errors:
                raise
            state.attempts = attempt + 1
            state.last_error = str(e)
            if attempt >= max_retries:
                raise APIRetryExhaustedError(
                    f"API call failed after {max_retries + 1} attempts: {e}", attempts=attempt + 1, last_error=e
                ) from e
            wait_time = calculate_backoff(
                attempt, retry_after=getattr(e, "retry_after", None), base=base_backoff, max_wait=max_backoff
            )
            state.total_wait_time += wait_time
            if on_retry:
                on_retry(state)
            time.sleep(wait_time)


def is_retryable_error(error: Exception, retryable_codes: set[int] = RETRYABLE_STATUS) -> bool:
    return isinstance(error, HTTPError) and error.status_code in retryable_codes


def format_retry_state(state: RetryState) -> str:
    if state.succeeded:
        return f"✓ Succeeded on attempt {state.attempts}"
    return f"✗ Failed after {state.attempts} attempts, waited {state.total_wait_time:.1f}s total"
