"""
PURPOSE:    Consumer idempotency on `processed_events(consumer, event_id)`: check before work, record in the SAME
            transaction as the side effect.
LAYER:      messaging
DEPENDS ON: messaging.outbox (ProcessedEvent), SQLAlchemy
USED BY:    consumers with DB side effects (media file processor, files.processed listener)

WHY the same transaction: if the side effect commits, the marker commits with it (a redelivery is skipped); if the
transaction rolls back or the process dies first, neither exists (the redelivery does the work again). A marker in
Redis or a separate transaction would leave a window where one exists without the other.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.messaging.outbox import ProcessedEvent


async def already_processed(session: AsyncSession, consumer: str, event_id: uuid.UUID) -> bool:
    """PERF: primary-key lookup."""
    stmt = select(ProcessedEvent.event_id).where(
        ProcessedEvent.consumer == consumer, ProcessedEvent.event_id == event_id
    )
    return (await session.scalar(stmt)) is not None


async def record_processed(session: AsyncSession, consumer: str, event_id: uuid.UUID) -> bool:
    """
    Insert the marker inside the caller's transaction. Returns False if another worker already recorded it
    (concurrent redelivery after a rebalance): the caller must then roll back its side effect.
    """
    result = await session.execute(
        insert(ProcessedEvent)
        .values(consumer=consumer, event_id=event_id)
        .on_conflict_do_nothing(index_elements=["consumer", "event_id"])
        .returning(ProcessedEvent.event_id)
    )
    return result.scalar_one_or_none() is not None
