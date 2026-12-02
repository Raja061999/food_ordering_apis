"""
PURPOSE:    BaseKafkaConsumer, the Template Method every consumer extends: deserialize -> schema check -> consume
            (dedupe -> handle -> mark processed) with retry-topic / DLQ routing on failure and tracing continued from
            the producer. The poll / pause / commit loop lives in messaging.consumer_loop.
LAYER:      messaging
DEPENDS ON: aiokafka (record type), opentelemetry, messaging.envelope / retry_policy / dlq, core.logging
USED BY:    messaging.consumer_loop (base + retry-tier loops), messaging.idempotent, workers, tests

Delivery guarantee: AT-LEAST-ONCE. An offset is committed only after its record was processed OR durably forwarded
to a retry tier / the DLQ. A crash in between replays the record, so consumers dedupe (processed_events).

RULES:
  - every consumer class DECLARES `ordering` (ConsumerOrdering.LAST_WRITE_WINS | COMMUTATIVE); class creation fails
    without it (ADR 0015). LAST_WRITE_WINS requires a DB-backed consumer (IdempotentDbConsumer: high-water mark).
  - forwarding (retry tier, DLQ) sends the ORIGINAL value + key bytes and the original headers, only adding / updating
    our `x-*` protocol headers (never re-serialized through the model: unknown fields survive to the DLQ).
  - if a forward FAILS, `ForwardFailedError` reaches the loop: the offset is NOT committed, the partition is paused
    with backoff, an ERROR is logged and `kafka_consumer_forward_failures_total` alerts.
  - undecodable bytes and an unsupported `schema_version` go straight to the DLQ (POISON / UNSUPPORTED_SCHEMA).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Protocol

import structlog
from aiokafka import ConsumerRecord
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import KAFKA_CONSUMER_DLQ, KAFKA_CONSUMER_OUTCOMES, KAFKA_CONSUMER_RETRIES
from app.messaging.dlq import DeadLetterReason, dead_letter_headers
from app.messaging.envelope import (
    EventEnvelope,
    Header,
    KafkaHeaders,
    PoisonMessageError,
    forward_headers,
    header_value,
)
from app.messaging.retry_policy import RetryPolicy, is_retryable

log = get_logger(LoggerName.CONSUMER)
tracer = trace.get_tracer("app.messaging")


class Publisher(Protocol):
    """What the consumer needs to forward failed records (EventProducer satisfies it)."""

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: KafkaHeaders) -> Any:
        """Publish bytes as-is."""
        ...


class ConsumerOrdering(StrEnum):
    """How a consumer copes with out-of-order delivery (ADR 0015). There is deliberately NO default."""

    LAST_WRITE_WINS = "LAST_WRITE_WINS"  # state replacement: skip events not newer than the aggregate's high-water
    COMMUTATIVE = "COMMUTATIVE"  # additive / order-free effects: never skip, rely on idempotency only


class Outcome(StrEnum):
    """What happened to one record."""

    PROCESSED = "PROCESSED"
    DUPLICATE = "DUPLICATE"
    STALE = "STALE"  # LAST_WRITE_WINS: not newer than what this consumer already applied for the aggregate
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DEAD_LETTERED = "DEAD_LETTERED"


class ForwardFailedError(Exception):
    """Publishing to a retry tier or the DLQ failed: the loop must NOT commit this offset (pause + retry)."""


@dataclass(frozen=True, slots=True)
class InboundRecord:
    """Broker-independent view of a consumed record (keeps the template testable without Kafka)."""

    topic: str
    partition: int
    offset: int
    key: bytes | None
    value: bytes | None
    headers: KafkaHeaders

    @classmethod
    def from_kafka(cls, record: ConsumerRecord[bytes, bytes]) -> InboundRecord:
        """Adapt an aiokafka ConsumerRecord."""
        return cls(
            topic=record.topic,
            partition=record.partition,
            offset=record.offset,
            key=record.key,
            value=record.value,
            headers=list(record.headers),
        )

    @property
    def attempt(self) -> int:
        """1 for a first delivery; incremented each time the record is forwarded to a retry tier."""
        return int(header_value(self.headers, Header.ATTEMPT.value) or 1)


class BaseKafkaConsumer(ABC):
    """
    PATTERN: Template Method. `process()` fixes the algorithm (deserialize -> schema check -> consume, with failure
        routing); `consume()` defaults to dedupe -> handle -> mark processed, and subclasses fill in `handle()`.

    WHY: every consumer must get idempotency, ordering, retries, DLQ, commits and tracing exactly right. Writing that
        once means a new consumer is ~20 lines of business logic and cannot forget a step.

    HOW TO EXTEND: subclass, set `topics` (PRIMARY topics only: the retry tiers get their own loops), `group_id` and
        `ordering`; implement `handle()`. For DB side effects extend IdempotentDbConsumer (prepare / apply) instead.
        Raise `NonRetryableError` for permanent failures; any other exception goes through the retry tiers to the DLQ.

    USED BY: messaging.consumer_loop; DemoPingConsumer, FilesProcessedListener, IdempotentDbConsumer subclasses.
    """

    topics: ClassVar[tuple[str, ...]]
    group_id: ClassVar[str]
    ordering: ClassVar[ConsumerOrdering]
    supported_schema_versions: ClassVar[frozenset[int]] = frozenset({1})
    max_records: ClassVar[int] = 100
    abstract_consumer: ClassVar[bool] = True  # intermediate bases set True; concrete consumers inherit False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.__dict__.get("abstract_consumer", False):
            return
        cls.abstract_consumer = False
        ordering = getattr(cls, "ordering", None)
        if not isinstance(ordering, ConsumerOrdering):
            raise TypeError(
                f"{cls.__name__} must declare `ordering = ConsumerOrdering.LAST_WRITE_WINS | COMMUTATIVE` (ADR 0015)"
            )
        if ordering is ConsumerOrdering.LAST_WRITE_WINS and not getattr(cls, "supports_high_water", False):
            raise TypeError(f"{cls.__name__}: LAST_WRITE_WINS needs a DB-backed consumer (extend IdempotentDbConsumer)")

    def __init__(self, settings: Settings, publisher: Publisher, *, retry_policy: RetryPolicy | None = None) -> None:
        self.settings = settings
        self.publisher = publisher
        self.retry_policy = retry_policy or RetryPolicy.from_settings(settings)

    # ------------------------------------------------------------ hooks (override as needed)
    def deserialize(self, record: InboundRecord) -> EventEnvelope:
        """Decode the record value (unknown fields ignored). Raise PoisonMessageError for undecodable input."""
        return EventEnvelope.from_bytes(record.value)

    async def is_duplicate(self, envelope: EventEnvelope) -> bool:
        """Has this consumer already processed `envelope.event_id`? Default: no dedupe."""
        return False

    @abstractmethod
    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        """The business reaction. Must be idempotent (at-least-once delivery)."""

    async def mark_processed(self, envelope: EventEnvelope) -> None:  # noqa: B027 - optional hook, no-op default
        """Record `event_id` as processed (non-DB consumers; DB consumers do it inside apply's transaction)."""

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        """Default consume step: dedupe -> handle -> mark. IdempotentDbConsumer overrides it (prepare / apply)."""
        if await self.is_duplicate(envelope):
            return Outcome.DUPLICATE
        await self.handle(envelope, record)
        await self.mark_processed(envelope)
        return Outcome.PROCESSED

    # ------------------------------------------------------------ the template method
    async def process(self, record: InboundRecord) -> Outcome:
        """
        Process one record end to end. Handler errors are routed (retry tier / DLQ) and never raise; only a failed
        FORWARD raises (ForwardFailedError): the loop then must not commit and retries the record later.
        """
        carrier = {k: v.decode(errors="replace") for k, v in record.headers if v is not None}
        parent = propagate.extract(carrier)  # continue the producer's trace: one trace spans API -> Kafka -> consumer
        with (
            tracer.start_as_current_span(
                f"process {record.topic}",
                context=parent,
                kind=SpanKind.CONSUMER,
                attributes={
                    "messaging.system": "kafka",
                    "messaging.destination.name": record.topic,
                    "messaging.consumer.group.name": self.group_id,
                    "messaging.kafka.offset": record.offset,
                    "messaging.destination.partition.id": str(record.partition),
                    "app.attempt": record.attempt,
                },
            ) as span,
            structlog.contextvars.bound_contextvars(
                topic=record.topic, partition=record.partition, offset=record.offset, attempt=record.attempt
            ),
        ):
            outcome = await self._process(record, span)
            KAFKA_CONSUMER_OUTCOMES.labels(group=self.group_id, outcome=outcome.value).inc()
            return outcome

    async def _process(self, record: InboundRecord, span: Any) -> Outcome:
        # STEP 1: decode. Poison -> DLQ immediately (retrying can never decode it).
        try:
            envelope = self.deserialize(record)
        except PoisonMessageError as exc:
            await self._dead_letter(record, DeadLetterReason.POISON, exc)
            span.set_status(Status(StatusCode.ERROR, "poison message"))
            return Outcome.DEAD_LETTERED
        # STEP 2: a schema this consumer does not understand -> DLQ (a newer consumer can replay it later).
        if envelope.schema_version not in self.supported_schema_versions:
            await self._dead_letter(
                record,
                DeadLetterReason.UNSUPPORTED_SCHEMA,
                PoisonMessageError(
                    f"schema_version {envelope.schema_version} not in {sorted(self.supported_schema_versions)}"
                ),
            )
            return Outcome.DEAD_LETTERED
        with structlog.contextvars.bound_contextvars(
            event_id=str(envelope.event_id), event_type=envelope.event_type, request_id=envelope.request_id
        ):
            span.set_attribute("messaging.message.id", str(envelope.event_id))
            # STEP 3: consume (dedupe / ordering / side effect), failures routed.
            try:
                outcome = await self.consume(envelope, record)
            except ForwardFailedError:
                raise
            except Exception as exc:  # noqa: BLE001 - every handler failure is routed (retry tier or DLQ)
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                return await self._route_failure(record, exc)
            log.info("consumer.outcome", outcome=outcome.value)
            return outcome

    # ------------------------------------------------------------ failure routing
    async def _route_failure(self, record: InboundRecord, exc: Exception) -> Outcome:
        retryable = is_retryable(exc)
        decision = self.retry_policy.next_step(record.topic, record.attempt, retryable=retryable)
        if decision.dead_letter:
            reason = DeadLetterReason.RETRIES_EXHAUSTED if retryable else DeadLetterReason.NON_RETRYABLE
            await self._dead_letter(record, reason, exc)
            return Outcome.DEAD_LETTERED
        assert decision.not_before is not None  # noqa: S101 - retry decisions always carry a due time
        headers = forward_headers(
            record.headers,
            **{
                Header.ATTEMPT.value: str(decision.attempt),
                Header.ORIGINAL_TOPIC.value: record.topic,
                Header.LAST_ERROR.value: f"{type(exc).__name__}: {exc}"[:500],
                Header.NOT_BEFORE.value: decision.not_before.isoformat(),
            },
        )
        await self._forward(decision.topic, record, headers)
        KAFKA_CONSUMER_RETRIES.labels(group=self.group_id, topic=record.topic).inc()
        log.warning(
            "consumer.retry_scheduled",
            retry_topic=decision.topic,
            next_attempt=decision.attempt,
            not_before=decision.not_before.isoformat(),
            error=type(exc).__name__,
        )
        return Outcome.RETRY_SCHEDULED

    async def _dead_letter(self, record: InboundRecord, reason: DeadLetterReason, exc: BaseException) -> None:
        decision = self.retry_policy.next_step(record.topic, record.attempt, retryable=False)
        headers = dead_letter_headers(
            record.headers, original_topic=record.topic, attempt=record.attempt, reason=reason, error=exc
        )
        await self._forward(decision.topic, record, headers)
        KAFKA_CONSUMER_DLQ.labels(group=self.group_id, topic=record.topic, reason=reason.value).inc()
        log.error("consumer.dead_lettered", dlq_topic=decision.topic, reason=reason.value, error=type(exc).__name__)

    async def _forward(self, topic: str, record: InboundRecord, headers: KafkaHeaders) -> None:
        """ORIGINAL value + key bytes, never re-serialized. A failure is raised as ForwardFailedError (no commit)."""
        try:
            await self.publisher.publish_raw(topic, value=record.value, key=record.key, headers=headers)
        except Exception as exc:
            raise ForwardFailedError(f"forward to {topic} failed: {type(exc).__name__}") from exc
