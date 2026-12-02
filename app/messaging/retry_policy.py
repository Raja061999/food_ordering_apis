"""
PURPOSE:    Decide where a failed message goes next: the next retry tier (`.retry.5s` -> `.retry.1m` -> `.retry.10m`)
            or the DLQ, and how errors are classified (retryable vs not).
LAYER:      messaging
DEPENDS ON: static_data.kafka_topics, messaging.envelope
USED BY:    messaging.base_consumer

Why retry TOPICS instead of retrying in place: a sleeping consumer blocks its whole partition (head-of-line
blocking) and risks exceeding max.poll.interval.ms. Forwarding the message to a delay tier lets the partition
keep flowing. Kafka has no native delayed delivery, so each retry tier has its OWN consumer group that pauses a
partition until the head record's `x-not-before` (messaging.consumer_loop, ADR 0006).

JITTER: `x-not-before` = now + delay x scale x (1 +- jitter), computed ONCE by the forwarder and stored in the header.
Every tier consumer compares it with its own clock: the effective delay is off by the clock skew between the two
hosts. Tolerance: hosts are NTP-synced (skew << 1 s), negligible against the shortest tier (5 s); a host whose
clock runs AHEAD processes a retry early by that skew, never loses it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.common.static_data.kafka_topics import DLQ_SUFFIX, RETRY_SUFFIXES

RETRY_DELAYS: dict[str, timedelta] = {
    ".retry.5s": timedelta(seconds=5),
    ".retry.1m": timedelta(minutes=1),
    ".retry.10m": timedelta(minutes=10),
}


class RetryableError(Exception):
    """Transient failure (timeout, dependency down, lock contention): worth retrying later."""


class NonRetryableError(Exception):
    """Permanent failure (business rule, bad data): retrying cannot help -> DLQ immediately."""


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Where to forward a failed message. `not_before` is None for the DLQ."""

    topic: str
    attempt: int
    not_before: datetime | None
    dead_letter: bool


def base_topic(topic: str) -> str:
    """Strip a retry/DLQ suffix: `foodapp.orders.events.v1.retry.1m` -> `foodapp.orders.events.v1`."""
    for suffix in (*RETRY_SUFFIXES, DLQ_SUFFIX):
        if topic.endswith(suffix):
            return topic[: -len(suffix)]
    return topic


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """
    Escalating retry tiers then DLQ.

    Params:
        max_attempts: total processing attempts including the first (default 4 = original + 3 retry tiers).
    """

    max_attempts: int = 4
    delay_scale: float = 1.0  # tests compress time; prod 1.0 (Settings refuses anything else in prod)
    jitter: float = 0.2  # +- fraction on each delay

    @classmethod
    def from_settings(cls, settings: Any) -> RetryPolicy:
        return cls(settings.KAFKA_MAX_ATTEMPTS, settings.KAFKA_RETRY_DELAY_SCALE, settings.KAFKA_RETRY_JITTER)

    def delay_for(self, suffix: str) -> timedelta:
        """Tier delay x scale x a random factor in [1 - jitter, 1 + jitter]."""
        factor = 1 + self.jitter * (secrets.randbelow(2001) / 1000 - 1)
        return RETRY_DELAYS[suffix] * self.delay_scale * factor

    def next_step(self, original_topic: str, failed_attempt: int, *, retryable: bool) -> RetryDecision:
        """
        Decide the destination after attempt number `failed_attempt` (1-based) failed.

        RULE: non-retryable errors and exhausted attempts go to `<original>.dlq`.
        """
        origin = base_topic(original_topic)
        next_attempt = failed_attempt + 1
        tier = failed_attempt - 1  # attempt 1 failed -> first tier
        if not retryable or next_attempt > self.max_attempts or tier >= len(RETRY_SUFFIXES):
            return RetryDecision(f"{origin}{DLQ_SUFFIX}", failed_attempt, None, dead_letter=True)
        suffix = RETRY_SUFFIXES[tier]
        not_before = datetime.now(UTC) + self.delay_for(suffix)
        return RetryDecision(f"{origin}{suffix}", next_attempt, not_before, dead_letter=False)


def is_retryable(exc: BaseException) -> bool:
    """
    Classify an exception.

    Unknown exceptions count as retryable: most surprises in a consumer are transient (network, DB failover),
    and a bounded number of retries ending in the DLQ is cheaper than losing a message to a wrong guess.
    """
    return not isinstance(exc, NonRetryableError)
