"""
PURPOSE:    Dead-letter helpers: the headers stamped on a DLQ record and a parsed view of one, used by monitoring
            and by scripts/dlq_replay.py (Phase 4) to inspect and replay messages.
LAYER:      messaging
DEPENDS ON: messaging.envelope
USED BY:    messaging.base_consumer, scripts/dlq_replay.py (Phase 4)

RULE: the DLQ keeps the ORIGINAL value bytes untouched (even undecodable ones), so a replay is byte-identical and
      a poison message can be fixed and re-published.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from app.messaging.envelope import Header, KafkaHeaders, forward_headers, header_value


class DeadLetterReason(StrEnum):
    """Why a message was dead-lettered."""

    POISON = "POISON"  # undecodable bytes / not an envelope
    UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"  # schema_version this consumer does not understand
    NON_RETRYABLE = "NON_RETRYABLE"  # handler raised NonRetryableError
    RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"


def dead_letter_headers(
    headers: KafkaHeaders, *, original_topic: str, attempt: int, reason: DeadLetterReason, error: BaseException
) -> KafkaHeaders:
    """Original headers (incl. traceparent) plus failure metadata. Error text is truncated and never a traceback."""
    return forward_headers(
        headers,
        **{
            Header.ORIGINAL_TOPIC.value: original_topic,
            Header.ATTEMPT.value: str(attempt),
            Header.DEAD_LETTER_REASON.value: reason.value,
            Header.LAST_ERROR.value: f"{type(error).__name__}: {error}"[:500],
            Header.FAILED_AT.value: datetime.now(UTC).isoformat(),
        },
    )


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """Parsed view of a DLQ record."""

    original_topic: str | None
    attempt: int
    reason: str | None
    last_error: str | None
    failed_at: str | None
    event_id: str | None

    @classmethod
    def from_headers(cls, headers: KafkaHeaders) -> DeadLetter:
        """Read the failure metadata stamped by `dead_letter_headers`."""
        return cls(
            original_topic=header_value(headers, Header.ORIGINAL_TOPIC.value),
            attempt=int(header_value(headers, Header.ATTEMPT.value) or 0),
            reason=header_value(headers, Header.DEAD_LETTER_REASON.value),
            last_error=header_value(headers, Header.LAST_ERROR.value),
            failed_at=header_value(headers, Header.FAILED_AT.value),
            event_id=header_value(headers, Header.EVENT_ID.value),
        )
