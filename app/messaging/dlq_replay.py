"""
PURPOSE:    Replay (or acknowledge) dead-lettered messages: select from a DLQ topic by filters, republish each to its
            ORIGINAL topic with the ORIGINAL key and value bytes, in original order per partition, throttled; record
            every replayed offset so a re-run after a crash never replays the same message twice.
LAYER:      messaging (ops)
DEPENDS ON: aiokafka, messaging.bookkeeping (dead_letters, dlq_replays), messaging.dlq_tracker, messaging.envelope
USED BY:    scripts/dlq_replay.py, tests

RULES:
  - who and why are mandatory (`actor`, `note`); every run (also dry runs) is a `dlq_replays` row.
  - the replayed record keeps `event_id` (inside the value): consumers DEDUPE a message that was in fact processed.
    INVARIANT: the replay window must not exceed the dedupe retention (DEDUPE_RETENTION_DAYS, processed_events):
    older messages are refused unless `force` (their markers may be pruned: a replay could double-apply).
  - a message already replayed DLQ_REPLAY_MAX_COUNT times (x-replay-count) is refused unless `force`.
  - crash safety: each message is marked REPLAYED (ledger) right after its publish is ACKED; a re-run skips it.
    A crash between the ack and that UPDATE replays that ONE message again: consumers dedupe it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.kafka_topics import DLQ_SUFFIX
from app.core.config import Settings
from app.core.logging import get_logger
from app.messaging.base_consumer import InboundRecord, Publisher
from app.messaging.bookkeeping import DeadLetterRow, DlqReplay
from app.messaging.dlq import DeadLetter
from app.messaging.dlq_tracker import record_dead_letter
from app.messaging.envelope import Header, KafkaHeaders, forward_headers, header_value
from app.messaging.retry_policy import base_topic

log = get_logger("app.dlq")
_FAILURE_HEADERS = {
    Header.NOT_BEFORE.value,
    Header.DEAD_LETTER_REASON.value,
    Header.LAST_ERROR.value,
    Header.FAILED_AT.value,
}


@dataclass(frozen=True, slots=True)
class ReplayFilters:
    topic: str  # base or `.dlq` topic
    since: datetime | None = None
    until: datetime | None = None
    event_ids: frozenset[str] = frozenset()
    error_reason: str | None = None
    limit: int | None = None

    @property
    def dlq(self) -> str:
        return self.topic if self.topic.endswith(DLQ_SUFFIX) else f"{self.topic}{DLQ_SUFFIX}"

    def as_json(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "since": self.since.isoformat() if self.since else None,
            "until": self.until.isoformat() if self.until else None,
            "event_ids": sorted(self.event_ids),
            "error_reason": self.error_reason,
            "limit": self.limit,
        }


@dataclass(slots=True)
class ReplayItem:
    position: str  # "<dlq>/<partition>/<offset>"
    event_id: str | None
    reason: str | None
    original_topic: str | None
    replay_count: int
    action: str  # replay | replayed | acknowledged | skip:<why>


@dataclass(slots=True)
class ReplayReport:
    run_id: uuid.UUID
    dry_run: bool
    items: list[ReplayItem] = field(default_factory=list)

    @property
    def replayed(self) -> int:
        return sum(i.action in ("replayed", "acknowledged") for i in self.items)

    @property
    def skipped(self) -> int:
        return sum(i.action.startswith("skip") for i in self.items)


async def read_dlq(settings: Settings, dlq: str) -> list[InboundRecord]:
    """Every record of the DLQ up to its CURRENT end (a snapshot: new arrivals during the run are not chased)."""
    # Partitions from the ADMIN client: an unattached consumer's metadata cache does not know unsubscribed topics.
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS, client_id="dlq-replay")
    await admin.start()
    try:
        described = await admin.describe_topics([dlq])
    finally:
        await admin.close()
    partitions = [TopicPartition(dlq, p["partition"]) for d in described for p in d.get("partitions", [])]
    if not partitions:
        return []
    consumer = AIOKafkaConsumer(
        bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS, enable_auto_commit=False, auto_offset_reset="earliest"
    )
    await consumer.start()
    try:
        consumer.assign(partitions)
        ends = await consumer.end_offsets(partitions)
        # Explicit seek to the beginning offsets (seek_to_beginning is resolved lazily and measured to report the END
        # position right after: the snapshot would read nothing).
        begins = await consumer.beginning_offsets(partitions)
        for tp, begin in begins.items():
            consumer.seek(tp, begin)
        out: list[InboundRecord] = []
        remaining = {tp for tp in partitions if ends[tp] > begins[tp]}
        deadline = time.monotonic() + 30
        while remaining and time.monotonic() < deadline:
            for tp, records in (await consumer.getmany(*remaining, timeout_ms=500)).items():
                for raw in records:
                    if raw.offset < ends[tp]:
                        out.append(InboundRecord.from_kafka(raw))
                if await consumer.position(tp) >= ends[tp]:
                    remaining.discard(tp)
        return sorted(out, key=lambda r: (r.partition, r.offset))  # original order per partition
    finally:
        await consumer.stop()


def _replay_headers(record: InboundRecord, count: int) -> KafkaHeaders:
    kept = [(k, v) for k, v in record.headers if k not in _FAILURE_HEADERS]
    return forward_headers(
        kept,
        **{
            Header.ATTEMPT.value: "1",
            Header.REPLAY_COUNT.value: str(count),
            Header.REPLAYED_AT.value: datetime.now(UTC).isoformat(),
            Header.REPLAYED_FROM.value: f"{record.topic}/{record.partition}/{record.offset}",
        },
    )


async def replay(
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    publisher: Publisher,
    filters: ReplayFilters,
    *,
    actor: str,
    note: str,
    dry_run: bool = False,
    acknowledge: bool = False,
    rate_per_s: float = 10.0,
    force: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ReplayReport:
    """See the module docstring. Returns what happened to every matching message."""
    if len(note.strip()) < 3 or not actor.strip():
        raise ValueError("--actor and --note (why this replay) are required")
    oldest_allowed = clock() - timedelta(days=settings.DEDUPE_RETENTION_DAYS)
    if filters.since is not None and filters.since < oldest_allowed and not force:
        raise ValueError(
            f"--since is older than the dedupe retention ({settings.DEDUPE_RETENTION_DAYS} days): replaying it could "
            "double-apply (processed_events may be pruned). Use --force only if you know the consumer is idempotent."
        )
    records = await read_dlq(settings, filters.dlq)
    async with factory() as session, session.begin():
        run = DlqReplay(actor=actor, note=note, filters=filters.as_json(), dry_run=dry_run)
        session.add(run)
        for record in records:  # the replay script also feeds the ledger (works even if the tracker lags)
            await record_dead_letter(session, record)
    report = ReplayReport(run.id, dry_run)
    pause = 1.0 / rate_per_s if rate_per_s > 0 else 0.0
    for record in records:
        meta = DeadLetter.from_headers(record.headers)
        item = ReplayItem(
            position=f"{record.topic}/{record.partition}/{record.offset}",
            event_id=meta.event_id,
            reason=meta.reason,
            original_topic=meta.original_topic,
            replay_count=int(header_value(record.headers, Header.REPLAY_COUNT.value) or 0),
            action="replay",
        )
        if not _matches(record, meta, filters, oldest_allowed if not force else None):
            continue
        if filters.limit is not None and len(report.items) >= filters.limit:
            break
        report.items.append(item)
        status = await _status(factory, record)
        if status != "ARRIVED" and not force:
            item.action = f"skip:already {status.lower()}"
            continue
        if item.replay_count >= settings.DLQ_REPLAY_MAX_COUNT and not force:
            item.action = f"skip:replayed {item.replay_count}x (max {settings.DLQ_REPLAY_MAX_COUNT}, use --force)"
            continue
        if item.original_topic is None:
            item.action = "skip:no x-original-topic"
            continue
        if dry_run:
            continue
        if acknowledge:
            await _resolve(factory, run.id, record, actor, note, status="ACKNOWLEDGED")
            item.action = "acknowledged"
            continue
        await publisher.publish_raw(
            base_topic(item.original_topic),  # a record dead-lettered from a retry tier goes back to the PRIMARY
            value=record.value,  # ORIGINAL bytes (incl. event_id): consumers dedupe
            key=record.key,  # ORIGINAL key: same partition, same per-aggregate order
            headers=_replay_headers(record, item.replay_count + 1),
        )
        await _resolve(factory, run.id, record, actor, note, status="REPLAYED")  # right after the ack
        item.action = "replayed"
        log.info("dlq.replayed", position=item.position, event_id=item.event_id, run_id=str(run.id))
        if pause:
            await asyncio.sleep(pause)  # --rate throttle (deliberate pacing, not a test wait)
    async with factory() as session, session.begin():
        await session.execute(
            update(DlqReplay)
            .where(DlqReplay.id == run.id)
            .values(finished_at=func.now(), replayed=report.replayed, skipped=report.skipped)
        )
    return report


def _matches(record: InboundRecord, meta: DeadLetter, f: ReplayFilters, oldest: datetime | None) -> bool:
    if f.event_ids and (meta.event_id or "") not in f.event_ids:
        return False
    if f.error_reason and meta.reason != f.error_reason:
        return False
    failed = datetime.fromisoformat(meta.failed_at) if meta.failed_at else None
    if failed is not None:
        if f.since and failed < f.since:
            return False
        if f.until and failed >= f.until:
            return False
        if oldest and failed < oldest:
            return False
    return True


async def _status(factory: async_sessionmaker[AsyncSession], record: InboundRecord) -> str:
    async with factory() as session:
        status = await session.scalar(
            select(DeadLetterRow.status).where(
                DeadLetterRow.dlq_topic == record.topic,
                DeadLetterRow.kafka_partition == record.partition,
                DeadLetterRow.kafka_offset == record.offset,
            )
        )
    return str(status or "ARRIVED")


async def _resolve(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    record: InboundRecord,
    actor: str,
    note: str,
    *,
    status: str,
) -> None:
    position = f"{record.topic}/{record.partition}/{record.offset}"
    async with factory() as session, session.begin():
        await session.execute(
            update(DeadLetterRow)
            .where(
                DeadLetterRow.dlq_topic == record.topic,
                DeadLetterRow.kafka_partition == record.partition,
                DeadLetterRow.kafka_offset == record.offset,
            )
            .values(
                status=status,
                replay_count=DeadLetterRow.replay_count + (1 if status == "REPLAYED" else 0),
                last_replay_id=run_id,
                resolved_at=func.now(),
                resolved_by=actor,
                note=note,
            )
        )
        await session.execute(
            update(DlqReplay)
            .where(DlqReplay.id == run_id)
            .values(
                offsets=func.coalesce(DlqReplay.offsets, func.jsonb_build_array()).op("||")(
                    func.jsonb_build_array(position)
                )
            )
        )
