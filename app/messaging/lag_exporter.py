"""
PURPOSE:    Consumer-lag exporter, run by a SEPARATE process (workers/kafka_monitor.py): a stopped or stuck consumer
            cannot report its own lag, so lag is measured from outside with the admin client.
LAYER:      messaging (ops)
DEPENDS ON: aiokafka (admin + an unattached consumer), messaging.bookkeeping (DLQ depth), core.metrics
USED BY:    workers/kafka_monitor.py, tests

Per (group, topic, partition), every KAFKA_LAG_INTERVAL_S:
  kafka_consumer_lag                           = end offset - committed offset (no commit yet: end - beginning)
  kafka_consumer_oldest_unprocessed_age_seconds = now - timestamp of the record AT the committed offset (0 if caught
                                                  up): "how long has the oldest unprocessed work been waiting"
  kafka_dlq_depth{topic}                        = dead_letters rows still ARRIVED (neither acknowledged nor replayed)
  kafka_dlq_oldest_unresolved_age_seconds{topic} = age of the oldest ARRIVED row (never auto-pruned: alert on it)
Labels are bounded: groups come from the code registry (workers.kafka_monitor), topics from static_data.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import (
    KAFKA_CONSUMER_LAG,
    KAFKA_CONSUMER_OLDEST_AGE,
    KAFKA_DLQ_DEPTH,
    KAFKA_DLQ_OLDEST_UNRESOLVED_AGE,
)
from app.messaging.bookkeeping import DeadLetterRow

log = get_logger("app.kafka_monitor")


@dataclass(frozen=True, slots=True)
class PartitionLag:
    group: str
    tp: TopicPartition
    committed: int | None
    end: int
    lag: int
    oldest_age_s: float


class LagExporter:
    """Measures every registered group from the outside."""

    def __init__(
        self,
        settings: Settings,
        groups: Mapping[str, Sequence[str]],
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.settings = settings
        self.groups = groups  # group -> topics it consumes
        self.session_factory = session_factory
        self._dlq_topics_seen: set[str] = set()

    async def sample(self) -> list[PartitionLag]:
        bootstrap = self.settings.KAFKA_BOOTSTRAP_SERVERS
        admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, client_id="lag-exporter")
        reader = AIOKafkaConsumer(bootstrap_servers=bootstrap, enable_auto_commit=False)
        await admin.start()
        await reader.start()
        out: list[PartitionLag] = []
        try:
            described = {
                d["topic"]: d
                for d in await admin.describe_topics(sorted({t for ts in self.groups.values() for t in ts}))
            }
            for group, topics in self.groups.items():
                tps = [
                    TopicPartition(t, p["partition"])
                    for t in topics
                    for p in described.get(t, {}).get("partitions", [])
                ]
                if not tps:
                    continue
                committed = {tp: meta.offset for tp, meta in (await admin.list_consumer_group_offsets(group)).items()}
                ends = await reader.end_offsets(tps)
                begins = await reader.beginning_offsets(tps)
                for tp in tps:
                    position = committed.get(tp, -1)
                    start = position if position is not None and position >= 0 else begins[tp]
                    lag = max(0, ends[tp] - start)
                    age = await self._oldest_age(reader, tp, start) if lag else 0.0
                    out.append(PartitionLag(group, tp, position if position >= 0 else None, ends[tp], lag, age))
        finally:
            await reader.stop()
            await admin.close()
        for item in out:
            labels = {"group": item.group, "topic": item.tp.topic, "partition": str(item.tp.partition)}
            KAFKA_CONSUMER_LAG.labels(**labels).set(item.lag)
            KAFKA_CONSUMER_OLDEST_AGE.labels(**labels).set(item.oldest_age_s)
        await self._dlq_depth()
        return out

    async def _oldest_age(self, reader: AIOKafkaConsumer, tp: TopicPartition, offset: int) -> float:
        """Timestamp of the record at `offset` (the first unprocessed one)."""
        reader.assign([tp])
        reader.seek(tp, offset)
        batch = await reader.getmany(tp, timeout_ms=2000, max_records=1)
        records = batch.get(tp, [])
        if not records:
            return 0.0
        return max(0.0, time.time() - float(records[0].timestamp) / 1000)

    async def _dlq_depth(self) -> None:
        if self.session_factory is None:
            return
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        DeadLetterRow.dlq_topic,
                        func.count(),
                        func.extract("epoch", func.now() - func.min(DeadLetterRow.arrived_at)),
                    )
                    .where(DeadLetterRow.status == "ARRIVED")  # PERF: ix_dead_letters_arrived (partial)
                    .group_by(DeadLetterRow.dlq_topic)
                )
            ).all()
        current = {topic for topic, _, _ in rows}
        for topic in self._dlq_topics_seen - current:  # everything resolved: back to 0, not a stale value
            KAFKA_DLQ_DEPTH.labels(topic=topic).set(0)
            KAFKA_DLQ_OLDEST_UNRESOLVED_AGE.labels(topic=topic).set(0)
        for topic, count, age in rows:
            KAFKA_DLQ_DEPTH.labels(topic=topic).set(count)
            KAFKA_DLQ_OLDEST_UNRESOLVED_AGE.labels(topic=topic).set(float(age or 0))
        self._dlq_topics_seen = current | self._dlq_topics_seen

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                lags = await self.sample()
                behind = [lag for lag in lags if lag.lag]
                if behind:
                    log.info("kafka.lag", partitions_behind=len(behind), max_lag=max(lag.lag for lag in behind))
            except Exception as exc:  # noqa: BLE001 - the monitor must keep running through broker hiccups
                log.warning("kafka.lag_sample_failed", error=type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.settings.KAFKA_LAG_INTERVAL_S)
