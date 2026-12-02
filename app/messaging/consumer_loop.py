"""
PURPOSE:    The consume loop around BaseKafkaConsumer.process(): one loop per consumer GROUP. A consumer runs its base
            loop (primary topics) plus one DELAY loop per retry tier, all as tasks in ONE worker process.
LAYER:      messaging
DEPENDS ON: aiokafka, messaging.base_consumer, messaging.topic_check, core.metrics
USED BY:    workers (via `consumer_tasks`), tests

Groups: `{group_id}` for the primaries, `{group_id}.retry.{5s|1m|10m}` for each tier (separate groups: a paused tier
never holds back the primary stream, and each tier's lag is visible on its own).

DELAY (tier loops): records of a partition are due in offset order (same delay per tier, x-not-before set once by
the forwarder). When the head record is not due: pause THAT partition, seek back to it, resume at x-not-before.
Other partitions keep flowing and the loop keeps polling while paused (getmany with a short timeout), so the broker
never sees a silent consumer: no rebalance even if every partition stays paused longer than max.poll.interval.ms.

COMMITS: only offsets of FULLY processed (or durably forwarded) records, after each partition batch.
REBALANCE: ConsumerRebalanceListener. On revoke it waits for the in-flight record to FINISH (a per-loop lock held
while one record is processed), then commits what is fully processed for the revoked partitions; the rest of that
partition's batch is abandoned (redelivered to the new owner). Assignor: RoundRobinPartitionAssignor (aiokafka's
default, set explicitly), eager protocol: every rebalance revokes all partitions first.
FORWARD FAILURE (retry / DLQ publish failed): no commit; seek back; pause the partition for an exponential backoff
(KAFKA_FORWARD_FAILURE_BACKOFF_S doubling, max 60 s); ERROR log + `kafka_consumer_forward_failures_total`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from aiokafka import AIOKafkaConsumer, ConsumerRebalanceListener, ConsumerRecord, TopicPartition
from aiokafka.coordinator.assignors.roundrobin import RoundRobinPartitionAssignor
from aiokafka.errors import CommitFailedError, IllegalStateError, KafkaError

from app.common.static_data.kafka_topics import DLQ_SUFFIX, RETRY_SUFFIXES
from app.core.logging import LoggerName, get_logger
from app.core.metrics import KAFKA_CONSUMER_FORWARD_FAILURES, KAFKA_CONSUMER_PAUSED_PARTITIONS
from app.messaging.base_consumer import BaseKafkaConsumer, ForwardFailedError, InboundRecord
from app.messaging.envelope import Header, header_value
from app.messaging.topic_check import ensure_topics

log = get_logger(LoggerName.CONSUMER)
MAX_FORWARD_BACKOFF_S = 60.0
POLL_TIMEOUT_MS = 500  # keep polling (heartbeats + max.poll.interval) even when every partition is paused
STOP_TIMEOUT_S = 30.0  # shutdown never hangs on an unreachable broker
Task = Callable[[asyncio.Event], Coroutine[Any, Any, None]]


def tier_name(suffix: str) -> str:
    return suffix.rsplit(".", 1)[-1]  # ".retry.5s" -> "5s"


def due_at(record: InboundRecord) -> datetime | None:
    """x-not-before of a retry-tier record (None = due now; malformed = due now, never stuck)."""
    raw = header_value(record.headers, Header.NOT_BEFORE.value)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


class _Listener(ConsumerRebalanceListener):  # type: ignore[misc]
    def __init__(self, loop: ConsumerLoop) -> None:
        self.loop = loop

    async def on_partitions_revoked(self, revoked: Any) -> None:
        await self.loop.on_revoked(set(revoked))

    async def on_partitions_assigned(self, assigned: Any) -> None:
        self.loop.on_assigned(set(assigned))


class ConsumerLoop:
    """One consumer group: poll -> (delay) -> process -> commit, with pause / resume and a rebalance listener."""

    def __init__(
        self,
        consumer: BaseKafkaConsumer,
        *,
        group_id: str,
        topics: tuple[str, ...],
        delayed: bool,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.consumer = consumer
        self.settings = consumer.settings
        self.group_id = group_id
        self.topics = topics
        self.delayed = delayed
        self.clock = clock
        self.kafka: AIOKafkaConsumer | None = None
        self.paused_until: dict[TopicPartition, float] = {}  # monotonic resume time
        self.backoff: dict[TopicPartition, float] = {}
        self.done: dict[TopicPartition, int] = {}  # next offset to commit (fully processed)
        self.revoked: set[TopicPartition] = set()
        self.in_flight = asyncio.Lock()
        self.polls = 0  # observable: the loop keeps polling while paused
        self.rebalances = 0

    # ------------------------------------------------------------ lifecycle
    def _build(self) -> AIOKafkaConsumer:
        return AIOKafkaConsumer(
            bootstrap_servers=self.settings.KAFKA_BOOTSTRAP_SERVERS,
            group_id=self.group_id,
            client_id=f"{self.settings.KAFKA_CLIENT_ID}-{self.group_id}",
            enable_auto_commit=False,  # SAFETY: manual commits only, after processing / forwarding
            auto_offset_reset="earliest",
            max_poll_interval_ms=self.settings.KAFKA_MAX_POLL_INTERVAL_MS,
            session_timeout_ms=10_000,
            heartbeat_interval_ms=3_000,
            partition_assignment_strategy=(RoundRobinPartitionAssignor,),
        )

    def related_topics(self) -> list[str]:
        """Everything this consumer reads or forwards to (validated before consuming)."""
        out: list[str] = []
        for primary in sorted(set(self.consumer.topics)):
            out += [primary, *(f"{primary}{s}" for s in RETRY_SUFFIXES), f"{primary}{DLQ_SUFFIX}"]
        return out

    async def run(self, stop: asyncio.Event) -> None:
        await ensure_topics(self.settings.KAFKA_BOOTSTRAP_SERVERS, self.related_topics(), client_id=self.group_id)
        self.kafka = self._build()
        await self.kafka.start()
        self.kafka.subscribe(list(self.topics), listener=_Listener(self))
        log.info("consumer.started", group_id=self.group_id, topics=list(self.topics), delayed=self.delayed)
        try:
            while not stop.is_set():
                await self.poll_once()
        finally:
            await self._stop_kafka()  # leaves the group: partitions rebalance immediately
            log.info("consumer.stopped", group_id=self.group_id)

    async def _stop_kafka(self) -> None:
        """
        Stop the aiokafka consumer without letting ITS internal cancellations escape.

        SAFETY: stopping while the broker is unreachable (e.g. SIGTERM during a Kafka outage or restart) makes aiokafka
        cancel its own fetch tasks, and that CancelledError surfaced from `stop()` in a task nobody cancelled (found
        by the broker-restart test). Only a cancellation of THIS task (Task.cancelling() > 0) propagates; otherwise log
        and finish the shutdown. Uncommitted offsets are simply redelivered (dedupe makes that safe).
        """
        assert self.kafka is not None  # noqa: S101 - started in run()
        try:
            await asyncio.wait_for(self.kafka.stop(), timeout=STOP_TIMEOUT_S)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            log.warning("consumer.stop_interrupted", group_id=self.group_id, reason="broker unreachable")
        except (TimeoutError, KafkaError) as exc:
            log.warning("consumer.stop_failed", group_id=self.group_id, error=type(exc).__name__)

    async def poll_once(self) -> None:
        assert self.kafka is not None  # noqa: S101 - started in run()
        self._resume_due()
        await self._commit(set(self.done))  # deferred commits (broker was unreachable) are retried first
        batches = await self.kafka.getmany(timeout_ms=self._poll_timeout_ms(), max_records=self.consumer.max_records)
        self.polls += 1
        for tp, records in batches.items():
            await self._process_partition(tp, records)
        KAFKA_CONSUMER_PAUSED_PARTITIONS.labels(group=self.group_id).set(len(self.paused_until))

    # ------------------------------------------------------------ per partition
    async def _process_partition(self, tp: TopicPartition, records: list[ConsumerRecord[bytes, bytes]]) -> None:
        assert self.kafka is not None  # noqa: S101
        self.revoked.discard(tp)
        for raw in records:
            if tp in self.revoked or tp in self.paused_until:
                break  # revoked mid-batch (abandon the rest) or paused by a previous record
            record = InboundRecord.from_kafka(raw)
            if self.delayed and (due := due_at(record)) is not None:
                wait_s = (due - self.clock()).total_seconds()
                if wait_s > 0:
                    self._pause(tp, raw.offset, wait_s, reason="not_due")
                    break
            async with self.in_flight:
                if tp in self.revoked:
                    break
                try:
                    await self.consumer.process(record)
                except ForwardFailedError as exc:
                    backoff = self.backoff.get(tp, self.settings.KAFKA_FORWARD_FAILURE_BACKOFF_S)
                    self.backoff[tp] = min(backoff * 2, MAX_FORWARD_BACKOFF_S)
                    KAFKA_CONSUMER_FORWARD_FAILURES.labels(group=self.group_id, topic=tp.topic).inc()
                    log.error(
                        "consumer.forward_failed_partition_paused",
                        group_id=self.group_id,
                        topic=tp.topic,
                        partition=tp.partition,
                        offset=raw.offset,
                        backoff_s=backoff,
                        error=str(exc),
                    )
                    self._pause(tp, raw.offset, backoff, reason="forward_failed")
                    break
                self.backoff.pop(tp, None)
                self.done[tp] = raw.offset + 1
        await self._commit({tp})

    def _pause(self, tp: TopicPartition, offset: int, seconds: float, *, reason: str) -> None:
        assert self.kafka is not None  # noqa: S101
        self.kafka.pause(tp)
        self.kafka.seek(tp, offset)  # the not-due / failed record is read again after resume
        self.paused_until[tp] = time.monotonic() + seconds
        log.info(
            "consumer.partition_paused",
            group_id=self.group_id,
            partition=tp.partition,
            reason=reason,
            for_s=round(seconds, 3),
        )

    def _resume_due(self) -> None:
        assert self.kafka is not None  # noqa: S101
        now = time.monotonic()
        for tp, until in list(self.paused_until.items()):
            if until <= now:
                del self.paused_until[tp]
                if tp in self.kafka.assignment():
                    self.kafka.resume(tp)

    def _poll_timeout_ms(self) -> int:
        if not self.paused_until:
            return POLL_TIMEOUT_MS
        soonest = min(self.paused_until.values()) - time.monotonic()
        return max(1, min(POLL_TIMEOUT_MS, int(soonest * 1000)))

    async def _commit(self, tps: set[TopicPartition]) -> None:
        assert self.kafka is not None  # noqa: S101
        offsets = {tp: self.done.pop(tp) for tp in tps if tp in self.done}
        if not offsets:
            return
        try:
            await self.kafka.commit(offsets)
        except (CommitFailedError, IllegalStateError) as exc:
            # The partitions moved to another member meanwhile: those records are redelivered there (dedupe).
            log.warning("consumer.commit_after_revoke", group_id=self.group_id, error=type(exc).__name__)
        except KafkaError as exc:
            # Broker / coordinator briefly unreachable (restart, failover): keep the offsets and retry the commit with
            # the next batch. Worst case the records are redelivered: consumers dedupe on event_id.
            for tp, offset in offsets.items():
                if tp not in self.revoked:
                    self.done[tp] = max(offset, self.done.get(tp, 0))
            log.warning("consumer.commit_deferred", group_id=self.group_id, error=type(exc).__name__)

    # ------------------------------------------------------------ rebalance listener
    async def on_revoked(self, revoked: set[TopicPartition]) -> None:
        """Finish the in-flight record first, then commit only fully processed offsets of the revoked partitions."""
        if revoked:  # the first join reports an empty revocation
            self.rebalances += 1
        self.revoked |= revoked
        async with self.in_flight:
            await self._commit(revoked)
        for tp in revoked:
            self.paused_until.pop(tp, None)
            self.backoff.pop(tp, None)
        log.info("consumer.partitions_revoked", group_id=self.group_id, count=len(revoked))

    def on_assigned(self, assigned: set[TopicPartition]) -> None:
        self.revoked -= assigned
        log.info("consumer.partitions_assigned", group_id=self.group_id, count=len(assigned))


def consumer_loops(consumer: BaseKafkaConsumer) -> list[ConsumerLoop]:
    """The base loop + one delay loop per retry tier: `{group}` and `{group}.retry.{tier}`."""
    loops = [ConsumerLoop(consumer, group_id=consumer.group_id, topics=consumer.topics, delayed=False)]
    for suffix in RETRY_SUFFIXES:
        loops.append(
            ConsumerLoop(
                consumer,
                group_id=f"{consumer.group_id}.retry.{tier_name(suffix)}",
                topics=tuple(f"{t}{suffix}" for t in consumer.topics),
                delayed=True,
            )
        )
    return loops


def consumer_tasks(consumer: BaseKafkaConsumer) -> list[Task]:
    """Tasks for ONE worker process (base + 3 tiers): the process count does not triple."""
    return [loop.run for loop in consumer_loops(consumer)]
