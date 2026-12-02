"""
PURPOSE:    The event envelope every Kafka message carries (SPEC 2.8), its (de)serialization, and the Kafka header
            names used for tracing and the retry/DLQ protocol.
LAYER:      messaging
DEPENDS ON: pydantic, orjson, common.ids, core.context
USED BY:    messaging.producer, messaging.base_consumer, outbox (Phase 4), every consumer

RULE: `event_id` is the idempotency key. Consumers dedupe on (consumer group, event_id), never on offsets.
RULE: payload schema changes bump `schema_version`; consumers must accept N and N-1 during a rollout.
RULE: WRITE strict, READ lenient. Building an envelope rejects unknown fields (`extra="forbid"`: no typos leave the
      producer); decoding IGNORES unknown fields, so a consumer still on version N accepts an event from a producer
      already on N+1 that added an optional field (rolling deploys; expand / contract).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.common.ids import uuid7
from app.core.context import get_request_context

KafkaHeaders = list[tuple[str, bytes]]


class Header(StrEnum):
    """Kafka header names. W3C `traceparent` is injected/extracted by OpenTelemetry under its own name."""

    EVENT_ID = "event_id"
    EVENT_TYPE = "event_type"
    REQUEST_ID = "request_id"
    # retry / DLQ protocol (messaging.retry_policy, messaging.dlq)
    ATTEMPT = "x-attempt"
    ORIGINAL_TOPIC = "x-original-topic"
    LAST_ERROR = "x-last-error"
    NOT_BEFORE = "x-not-before"
    FAILED_AT = "x-failed-at"
    DEAD_LETTER_REASON = "x-dead-letter-reason"
    ORIGINAL_TRACEPARENT = "x-original-traceparent"  # the producer's traceparent, kept when forwarding
    REPLAY_COUNT = "x-replay-count"
    REPLAYED_AT = "x-replayed-at"
    REPLAYED_FROM = "x-replayed-from"  # "<dlq topic>/<partition>/<offset>"


class PoisonMessageError(Exception):
    """The record cannot be decoded into an EventEnvelope; retrying can never help -> DLQ immediately."""


class EventEnvelope(BaseModel):
    """
    Immutable event wrapper.

    Partition key = `aggregate_id`, so all events of one order land on one partition and keep their order.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: uuid.UUID = Field(default_factory=uuid7, description="Idempotency key (UUIDv7)")
    event_type: str = Field(description="e.g. OrderPlaced", examples=["OrderPlaced"])
    schema_version: int = Field(default=1, ge=1)
    aggregate_type: str = Field(examples=["order"])
    aggregate_id: str = Field(description="Partition key", examples=["01927f0e-...-order-id"])
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    producer: str = Field(description="Service that emitted the event", examples=["food-api"])
    request_id: str | None = Field(default=None, description="Originating HTTP request id, for log correlation")
    trace_id: str | None = Field(default=None, description="Originating trace id (also in `traceparent` header)")
    aggregate_version: int | None = Field(
        default=None,
        ge=1,
        description="The aggregate's version AFTER this change, read from its own row in the producing transaction; "
        "LAST_WRITE_WINS consumers skip anything not newer (ADR 0015). None for unversioned events.",
    )
    payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def new(
        cls, *, event_type: str, aggregate_type: str, aggregate_id: str, producer: str, payload: dict[str, Any]
    ) -> EventEnvelope:
        """Create an event, copying request_id/trace_id from the current request context when there is one."""
        ctx = get_request_context()
        return cls(
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            producer=producer,
            payload=payload,
            request_id=ctx.request_id if ctx else None,
            trace_id=ctx.trace_id if ctx else None,
        )

    def to_bytes(self) -> bytes:
        """JSON-encode (orjson: fast, UUID/datetime aware)."""
        return orjson.dumps(self.model_dump(mode="json"))

    @classmethod
    def from_bytes(cls, raw: bytes | None) -> EventEnvelope:
        """
        Decode and validate.

        Raises:
            PoisonMessageError: empty, not JSON, or not a valid envelope.
        """
        if not raw:
            raise PoisonMessageError("empty message value")
        try:
            data = orjson.loads(raw)
            if not isinstance(data, dict):
                raise PoisonMessageError("envelope is not a JSON object")
            known = {k: v for k, v in data.items() if k in cls.model_fields}  # READ lenient: ignore unknown fields
            return cls.model_validate(known)
        except (orjson.JSONDecodeError, ValidationError) as exc:
            raise PoisonMessageError(f"undecodable envelope: {type(exc).__name__}") from exc

    def key(self) -> bytes:
        """Kafka partition key."""
        return self.aggregate_id.encode()

    def headers(self) -> KafkaHeaders:
        """Base headers. `traceparent` is added by the OTel aiokafka instrumentation at send time."""
        headers: KafkaHeaders = [
            (Header.EVENT_ID.value, str(self.event_id).encode()),
            (Header.EVENT_TYPE.value, self.event_type.encode()),
        ]
        if self.request_id:
            headers.append((Header.REQUEST_ID.value, self.request_id.encode()))
        return headers


def header_value(headers: KafkaHeaders | tuple[tuple[str, bytes], ...] | None, name: str) -> str | None:
    """Last value of header `name` decoded as UTF-8 (Kafka allows duplicates; the latest wins)."""
    found: str | None = None
    for key, value in headers or ():
        if key == name and value is not None:
            found = value.decode(errors="replace")
    return found


# W3C trace-context headers. Stripped before forwarding so the OTel instrumentation injects the CURRENT span
# (the consumer's) instead of appending a second, conflicting `traceparent`.
TRACE_CONTEXT_HEADERS = frozenset({"traceparent", "tracestate", "baggage"})


def forward_headers(headers: KafkaHeaders, **updates: str) -> KafkaHeaders:
    """
    Headers for a FORWARDED record (retry tier, DLQ, replay): every original header is kept byte-for-byte, in order;
    only our `x-*` protocol headers named in `updates` are replaced (last value wins anyway). Trace context is the
    one exception: the producer's `traceparent` moves to `x-original-traceparent` (first hop only) and the
    instrumentation injects the forwarding span's own, so a record never carries two conflicting traceparents.
    """
    original_tp = header_value(headers, "traceparent")
    extra = dict(updates)
    if original_tp and header_value(headers, Header.ORIGINAL_TRACEPARENT.value) is None:
        extra[Header.ORIGINAL_TRACEPARENT.value] = original_tp
    dropped = set(extra) | TRACE_CONTEXT_HEADERS
    kept = [(k, v) for k, v in headers if k not in dropped]
    return kept + [(k, v.encode()) for k, v in extra.items()]


def replace_headers(headers: KafkaHeaders, **updates: str) -> KafkaHeaders:
    """
    Copy `headers` for forwarding: replace (not append) the given header names and drop trace-context headers.

    Keys use Header enum *values*.
    """
    dropped = set(updates) | TRACE_CONTEXT_HEADERS
    kept = [(k, v) for k, v in headers if k not in dropped]
    return kept + [(k, v.encode()) for k, v in updates.items()]
