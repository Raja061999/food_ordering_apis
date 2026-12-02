"""
PURPOSE:    IdempotentDbConsumer: the two-phase framework for consumers with database side effects
            (prepare OUTSIDE any transaction, apply in ONE short transaction with the dedupe marker and the ordering
            check), plus the atomic high-water statement for LAST_WRITE_WINS consumers.
LAYER:      messaging
DEPENDS ON: messaging.base_consumer, messaging.idempotency (processed_events), messaging.bookkeeping, core.uow
USED BY:    FileProcessingConsumer (media); Phase 5+ consumers (inventory, loyalty, notifications, ...)

RULES (ADR 0015):
  - `prepare()` does slow / external READ-ish work (S3 reads, virus scan, thumbnails) with NO transaction open, and
    must be safe to repeat (a redelivery runs it again).
  - `apply()` runs in ONE short transaction: processed_events (consumer_name, event_id) insert + ordering check +
    the state change, committed together. A duplicate (marker already there, e.g. a concurrent redelivery after a
    rebalance) rolls the whole transaction back.
  - EXTERNAL side effects (SMS, e-mail, HTTP calls, payments) NEVER run in apply(): write an outbox COMMAND in the
    transaction and let its consumer call the provider with the provider's idempotency key (= event_id).
  - `after_commit()` may clean up (e.g. delete a rejected object); it must be idempotent too.
  - The Postgres role caps an open transaction at idle_in_transaction_session_timeout (30 s for food_app), so a bug
    that holds a transaction across slow work fails loudly instead of holding locks forever.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import Any, ClassVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import LoggerName, get_logger
from app.core.metrics import KAFKA_CONSUMER_STALE
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Outcome, Publisher
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotency import already_processed, record_processed

log = get_logger(LoggerName.CONSUMER)

# ONE atomic statement: insert the first version, or raise the stored one ONLY if the new one is higher.
# No row returned = the event is not newer than what this consumer already applied (STALE).
_ADVANCE_HIGH_WATER = text(
    """
    INSERT INTO consumer_offsets_by_aggregate (consumer, aggregate_type, aggregate_id, version, updated_at)
    VALUES (:consumer, :aggregate_type, :aggregate_id, :version, now())
    ON CONFLICT (consumer, aggregate_type, aggregate_id) DO UPDATE
       SET version = EXCLUDED.version, updated_at = now()
     WHERE consumer_offsets_by_aggregate.version < EXCLUDED.version
    RETURNING version
    """
)


async def advance_high_water(
    session: AsyncSession, consumer: str, aggregate_type: str, aggregate_id: str, version: int
) -> bool:
    """True = newer (apply it); False = STALE (skip). Inside the caller's transaction (row lock until COMMIT)."""
    row = (
        await session.execute(
            _ADVANCE_HIGH_WATER,
            {"consumer": consumer, "aggregate_type": aggregate_type, "aggregate_id": aggregate_id, "version": version},
        )
    ).first()
    return row is not None


class IdempotentDbConsumer(BaseKafkaConsumer):
    """
    PATTERN: Template Method (specialises BaseKafkaConsumer.consume): fast dedupe -> prepare (no tx) ->
        [one transaction: marker -> ordering -> apply] -> after_commit.

    WHY: "exactly-once effect" on at-least-once delivery needs the dedupe marker and the state change in the SAME
        transaction, and that transaction must stay short (never across a virus scan). Getting the order of those
        steps right once, here, is cheaper than in every consumer.

    HOW TO EXTEND: subclass, set topics / group_id / ordering, implement prepare() (repeat-safe, no transaction) and
        apply(uow, envelope, prepared) (state change only; raise NonRetryableError for bad data). Optional
        after_commit(). `consumer_name` (default: group_id) keys processed_events and the high-water rows.

    USED BY: FileProcessingConsumer; Phase 5+ DB consumers.
    """

    abstract_consumer: ClassVar[bool] = True
    supports_high_water: ClassVar[bool] = True
    consumer_name: ClassVar[str] = ""

    def __init__(
        self, settings: Any, publisher: Publisher, *, session_factory: async_sessionmaker[AsyncSession], **kw: Any
    ) -> None:
        super().__init__(settings, publisher, **kw)
        self.session_factory = session_factory

    @property
    def name(self) -> str:
        return self.consumer_name or self.group_id

    @abstractmethod
    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        """Slow / external work with NO transaction open. Must be safe to repeat."""

    @abstractmethod
    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        """The state change, inside the framework's transaction (do NOT commit; no external calls)."""

    async def after_commit(self, envelope: EventEnvelope, prepared: Any) -> None:
        """Idempotent post-commit cleanup."""

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:  # pragma: no cover - unused
        raise NotImplementedError("IdempotentDbConsumer uses prepare() / apply()")

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        # STEP 1: cheap dedupe read (the authoritative check is the marker INSERT in step 3).
        async with self.session_factory() as session:
            if await already_processed(session, self.name, envelope.event_id):
                return Outcome.DUPLICATE
        # STEP 2: slow work, no transaction.
        prepared = await self.prepare(envelope, record)
        # STEP 3: one short transaction: marker -> ordering -> state change.
        async with UnitOfWork(self.session_factory) as uow:
            if not await record_processed(uow.session, self.name, envelope.event_id):
                await uow.rollback()
                return Outcome.DUPLICATE
            if self.ordering is ConsumerOrdering.LAST_WRITE_WINS and envelope.aggregate_version is not None:
                fresh = await advance_high_water(
                    uow.session, self.name, envelope.aggregate_type, envelope.aggregate_id, envelope.aggregate_version
                )
                if not fresh:
                    await uow.commit()  # the marker is kept: this event is settled (skipped), never re-evaluated
                    KAFKA_CONSUMER_STALE.labels(consumer=self.name).inc()
                    log.info("consumer.stale_skipped", aggregate_version=envelope.aggregate_version)
                    return Outcome.STALE
            await self.apply(uow, envelope, prepared)
            await uow.commit()
        await self.after_commit(envelope, prepared)
        return Outcome.PROCESSED
