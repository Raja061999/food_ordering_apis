"""
PURPOSE:    CircuitBreaker: stop calling a dependency that keeps failing, fail fast while it is "open", and probe it
            again after a cool-down (half-open). Used with a timeout around every slow external call.
LAYER:      core (resilience)
DEPENDS ON: stdlib
USED BY:    core.scanner (ClamAV), later: payment gateway, SMS/email providers, OpenSearch (SPEC 2.12)
"""

from __future__ import annotations

import time
from enum import StrEnum

from app.core.logging import get_logger

log = get_logger()


class BreakerState(StrEnum):
    CLOSED = "closed"  # calls flow; failures are counted
    OPEN = "open"  # calls fail fast until `reset_after_s` elapses
    HALF_OPEN = "half_open"  # one trial call decides: success closes, failure re-opens


class CircuitOpenError(Exception):
    """The breaker is open: the dependency is considered down (fail fast, retry later)."""


class CircuitBreaker:
    """
    PATTERN: Circuit Breaker (resilience). Wraps calls to one dependency.

    WHY: when ClamAV (or a payment gateway) is down, every call would otherwise wait for its full timeout, tie up a
        worker and pile up load on the struggling dependency. After `failure_threshold` consecutive failures the
        breaker opens and callers fail immediately (the event goes to a retry tier); after `reset_after_s` one
        trial call is let through to see whether it recovered.

    HOW TO EXTEND: one breaker per dependency instance; `before_call()` / `record_success()` / `record_failure()`
        around the call (with a timeout: a hang must count as a failure).

    USED BY: core.scanner.GuardedScanner.
    """

    def __init__(self, name: str, *, failure_threshold: int, reset_after_s: float) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self.failures = 0
        self.opened_at: float | None = None
        self._state = BreakerState.CLOSED

    @property
    def state(self) -> BreakerState:
        cooled_down = self.opened_at is not None and time.monotonic() - self.opened_at >= self.reset_after_s
        if self._state is BreakerState.OPEN and cooled_down:
            self._state = BreakerState.HALF_OPEN
        return self._state

    def before_call(self) -> None:
        """Raise CircuitOpenError while open (half-open lets the trial call through)."""
        if self.state is BreakerState.OPEN:
            raise CircuitOpenError(f"{self.name} circuit open")

    def record_success(self) -> None:
        if self._state is not BreakerState.CLOSED:
            log.info("breaker.closed", breaker=self.name)
        self.failures = 0
        self.opened_at = None
        self._state = BreakerState.CLOSED

    def record_failure(self) -> None:
        self.failures += 1
        if self._state is BreakerState.HALF_OPEN or self.failures >= self.failure_threshold:
            if self._state is not BreakerState.OPEN:
                log.warning("breaker.opened", breaker=self.name, failures=self.failures)
            self._state = BreakerState.OPEN
            self.opened_at = time.monotonic()
