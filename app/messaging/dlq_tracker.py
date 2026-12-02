"""
PURPOSE:    The DLQ ledger: record every message that arrives in any `.dlq` topic into `dead_letters` (status ARRIVED),
            so DLQ DEPTH = ARRIVED rows (arrived minus acknowledged-or-replayed) and an arrival-rate metric can alert.
LAYER:      messaging
DEPENDS ON: aiokafka, messaging.bookkeeping, messaging.dlq, core.metrics
USED BY:    workers/kafka_monitor.py (DlqTracker loop), scripts/dlq_replay.py (records what it reads too), tests

WHY a raw loop and not BaseKafkaConsumer: DLQ records are often undecodable on purpose (POISON); the template would
dead-letter them AGAIN. The tracker never decodes the value and never forwards: it only reads headers and upserts.
ordering = COMMUTATIVE: the upsert is idempotent per (dlq_topic, partition, offset); order does not matter.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import ClassVar

from aiokafka import AIOKafkaConsumer
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.kafka_topics import Topic, dlq_topic
from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import KAFKA_DLQ_ARRIVALS
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord
from app.messaging.bookkeeping import DeadLetterRow
from app.messaging.dlq import DeadLetter
from app.messaging.envelope import Header, header_value

log = get_logger(LoggerName.CONSUMER)


def _parse_time(raw: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


async def record_dead_letter(session: AsyncSession, record: InboundRecord) -> bool:
    """Upsert the ledger row for one DLQ record (caller commits). True if it was new."""
    meta = DeadLetter.from_headers(record.headers)
    result = await session.execute(
        insert(DeadLetterRow)
        .values(
            dlq_topic=record.topic,
            kafka_partition=record.partition,
            kafka_offset=record.offset,
            original_topic=meta.original_topic,
            event_id=meta.event_id,
            event_type=header_value(record.headers, Header.EVENT_TYPE.value),
            reason=meta.reason,
            last_error=(meta.last_error or "")[:500] or None,
            failed_at=_parse_time(meta.failed_at),
        )
        .on_conflict_do_nothing(index_elements=["dlq_topic", "kafka_partition", "kafka_offset"])
        .returning(DeadLetterRow.id)
    )
    return result.scalar_one_or_none() is not None


def dlq_topics() -> list[str]:
    """Every registered DLQ topic."""
    return [dlq_topic(t) for t in Topic]


class DlqTracker:
    """Consumes every `.dlq` topic (group `ops.dlq-tracker`) into the ledger; commits after each batch."""

    group_id: ClassVar[str] = "ops.dlq-tracker"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    def __init__(self, settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.topics = dlq_topics()

    async def run(self, stop: asyncio.Event) -> None:
        consumer = AIOKafkaConsumer(
            *self.topics,
            bootstrap_servers=self.settings.KAFKA_BOOTSTRAP_SERVERS,
            group_id=self.group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        await consumer.start()
        try:
            while not stop.is_set():
                batches = await consumer.getmany(timeout_ms=1000, max_records=200)
                for tp, records in batches.items():
                    async with self.session_factory() as session, session.begin():
                        for raw in records:
                            if await record_dead_letter(session, InboundRecord.from_kafka(raw)):
                                KAFKA_DLQ_ARRIVALS.labels(topic=tp.topic).inc()
                    await consumer.commit({tp: records[-1].offset + 1})
                    log.info("dlq.recorded", topic=tp.topic, count=len(records))
        finally:
            await consumer.stop()
