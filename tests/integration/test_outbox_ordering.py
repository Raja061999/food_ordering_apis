"""Phase 4a Part 0: per-aggregate ORDER of the outbox with TWO publisher instances running concurrently (SKIP LOCKED).

Invariant under test: for every aggregate, event n+1 is never SENT before event n was ACKNOWLEDGED by the broker, and
the acknowledged order equals `seq` order. The fake broker acks after random delays and fails ~15 % of sends, so failed
rows are re-claimed (by either publisher) and the race "head committed while the other publisher's claim runs" is
exercised many times per run. A second test checks the same end to end on real Kafka.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import socket
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import pytest
from aiokafka.structs import RecordMetadata
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.messaging.envelope import EventEnvelope
from app.messaging.outbox_publisher import OutboxPublisher
from app.messaging.producer import EventProducer
from tests.conftest import REQUIRE_KAFKA, DbApp, make_settings
from tests.integration.auth_helpers import db_fetch
from tests.integration.coupon_support import sql
from tests.integration.test_outbox_kafka import _end_offsets, _read_since

pytestmark = pytest.mark.db
AGGREGATES, EVENTS_PER_AGGREGATE = 20, 15
BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:59092")


@dataclass
class FakeBroker:
    """Shared by both publishers: records every send start and every ack, in real time order."""

    rng: random.Random
    failure_rate: float = 0.15
    log: list[tuple[str, str, int, int]] = field(default_factory=list)  # (kind, aggregate, seq, publisher)
    seq_of: dict[uuid.UUID, int] = field(default_factory=dict)

    def enqueuer(self, publisher: int) -> Any:
        broker = self

        class Enqueuer:
            async def enqueue(self, topic: str, envelope: EventEnvelope) -> asyncio.Future[RecordMetadata]:
                seq = broker.seq_of[envelope.event_id]
                broker.log.append(("send", envelope.aggregate_id, seq, publisher))
                future: asyncio.Future[RecordMetadata] = asyncio.get_running_loop().create_future()

                async def settle() -> None:
                    await asyncio.sleep(broker.rng.uniform(0, 0.006))
                    if broker.rng.random() < broker.failure_rate:
                        future.set_exception(ConnectionError("broker hiccup"))
                    else:
                        broker.log.append(("ack", envelope.aggregate_id, seq, publisher))
                        future.set_result(None)

                asyncio.get_running_loop().create_task(settle())
                return future

        return Enqueuer()


async def _insert_events(app: DbApp, aggregates: list[str], per_aggregate: int) -> None:
    """Interleaved across aggregates (A1 B1 C1 ... A2 B2 ...), one INSERT each so `seq` follows this order."""
    for n in range(per_aggregate):
        for agg in aggregates:
            await sql(
                app.db,
                "INSERT INTO outbox_events "
                "(id, topic, aggregate_type, aggregate_id, event_type, schema_version, payload) "
                "VALUES ($1, $2, 'demo', $3, 'Ping', 1, CAST($4 AS jsonb))",
                uuid.uuid4(),
                Topic.DEMO_PING.value,
                agg,
                json.dumps({"n": n}),
            )


async def _run_until_drained(publishers: list[OutboxPublisher], app: DbApp, within_s: float = 60) -> None:
    deadline = time.monotonic() + within_s

    async def loop(p: OutboxPublisher) -> None:
        while time.monotonic() < deadline:
            batch = await p.publish_batch()
            if batch.claimed == 0:
                left = await db_fetch(app.db, "SELECT count(*) AS n FROM outbox_events WHERE published_at IS NULL")
                if left[0]["n"] == 0:
                    return
                await asyncio.sleep(0.002)  # other publisher holds the heads right now

    await asyncio.wait_for(asyncio.gather(*(loop(p) for p in publishers)), timeout=within_s)


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_two_publishers_never_reorder_an_aggregate(db_app: DbApp, seed: int) -> None:
    aggregates = [f"agg-{seed}-{i:02d}" for i in range(AGGREGATES)]
    await _insert_events(db_app, aggregates, EVENTS_PER_AGGREGATE)
    rows = await db_fetch(db_app.db, "SELECT id, seq FROM outbox_events")
    rng = random.Random(seed)  # noqa: S311 - seeded, reproducible test randomness
    broker = FakeBroker(rng, seq_of={r["id"]: r["seq"] for r in rows})
    settings = make_settings(DATABASE_URL=db_app.db.app_url, OUTBOX_BATCH_SIZE=7, OUTBOX_PUBLISH_TIMEOUT_S=1.0)
    engines = [create_async_engine(db_app.db.app_url) for _ in range(2)]
    publishers = [
        OutboxPublisher(async_sessionmaker(engines[i], expire_on_commit=False), broker.enqueuer(i), settings)
        for i in range(2)
    ]
    try:
        await _run_until_drained(publishers, db_app)
    finally:
        for engine in engines:
            await engine.dispose()

    acked_at: dict[int, int] = {}
    for position, (kind, _, seq, _) in enumerate(broker.log):
        if kind == "ack" and seq not in acked_at:
            acked_at[seq] = position
    for agg in aggregates:
        expected = sorted({seq for kind, a, seq, _ in broker.log if a == agg})
        assert len(expected) == EVENTS_PER_AGGREGATE
        # (1) event n+1 is never sent before event n was acked
        for position, (kind, a, seq, _) in enumerate(broker.log):
            if kind == "send" and a == agg and seq != expected[0]:
                previous = expected[expected.index(seq) - 1]
                assert acked_at[previous] < position, f"{agg}: seq {seq} sent before seq {previous} was acked"
        # (2) first acks arrive in seq order
        first_acks = sorted((acked_at[s], s) for s in expected)
        assert [s for _, s in first_acks] == expected
    used = {p for kind, _, _, p in broker.log if kind == "send"}
    assert used == {0, 1}  # both publishers really took part
    resends = sum(kind == "send" for kind, *_ in broker.log) - AGGREGATES * EVENTS_PER_AGGREGATE
    assert resends > 0  # failures happened and were re-claimed
    unpublished = await db_fetch(db_app.db, "SELECT count(*) AS n FROM outbox_events WHERE published_at IS NULL")
    assert unpublished[0]["n"] == 0


@pytest.mark.kafka
async def test_two_publishers_on_real_kafka_keep_per_key_order(db_app: DbApp) -> None:
    host, _, port = BOOTSTRAP.split(",")[0].partition(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip(f"Kafka not reachable at {BOOTSTRAP}")
    topic = Topic.DEMO_PING.value
    run = uuid.uuid4().hex[:6]
    aggregates = [f"kafka-{run}-{i:02d}" for i in range(8)]
    await _insert_events(db_app, aggregates, 10)
    settings = make_settings(DATABASE_URL=db_app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP, OUTBOX_BATCH_SIZE=3)
    start = await _end_offsets(topic)
    engines = [create_async_engine(db_app.db.app_url) for _ in range(2)]
    try:
        async with EventProducer(settings) as p1, EventProducer(settings) as p2:
            publishers = [
                OutboxPublisher(async_sessionmaker(engines[0], expire_on_commit=False), p1, settings),
                OutboxPublisher(async_sessionmaker(engines[1], expire_on_commit=False), p2, settings),
            ]
            await _run_until_drained(publishers, db_app)
    finally:
        for engine in engines:
            await engine.dispose()
    seen: dict[str, list[int]] = defaultdict(list)
    for rec in sorted(await _read_since(topic, start, 80), key=lambda r: (r.partition, r.offset)):
        env = EventEnvelope.from_bytes(rec.value)
        if env.aggregate_id in aggregates and env.payload["n"] not in seen[env.aggregate_id]:  # first occurrence
            seen[env.aggregate_id].append(env.payload["n"])
    assert {agg: seen[agg] for agg in aggregates} == {agg: list(range(10)) for agg in aggregates}


# ---------------------------------------------------------------- the PRODUCER rule behind the order
_INSERT = (
    "INSERT INTO outbox_events (id, topic, aggregate_type, aggregate_id, event_type, schema_version, payload) "
    "VALUES ($1, 'foodapp.demo.ping.v1', 'demo', $2, 'Ping', 1, CAST($3 AS jsonb)) RETURNING seq"
)


async def _publish_all(app: DbApp, broker: FakeBroker) -> list[str]:
    rows = await db_fetch(app.db, "SELECT id, seq FROM outbox_events")
    broker.seq_of = {r["id"]: r["seq"] for r in rows}
    engine = create_async_engine(app.db.app_url)
    publisher = OutboxPublisher(
        async_sessionmaker(engine, expire_on_commit=False),
        broker.enqueuer(0),
        make_settings(DATABASE_URL=app.db.app_url),
    )
    try:
        while (await publisher.publish_batch()).claimed:
            pass
    finally:
        await engine.dispose()
    return [str(seq) for kind, _, seq, _ in broker.log if kind == "ack"]


async def test_without_the_aggregate_row_lock_commit_order_can_invert_seq_order(db_app: DbApp) -> None:
    """WHY the producer rule exists: `seq` is assigned at INSERT; a transaction that inserts first but commits LAST is
    published last. Publishers cannot fix this (they only see committed rows)."""
    url = db_app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://")
    t1, t2 = await asyncpg.connect(url), await asyncpg.connect(url)
    try:
        tx1 = t1.transaction()
        await tx1.start()
        first = await t1.fetchval(_INSERT, uuid.uuid4(), "agg-x", json.dumps({"n": 1}))  # lower seq, still open
        second = await t2.fetchval(_INSERT, uuid.uuid4(), "agg-x", json.dumps({"n": 2}))  # autocommit
        broker = FakeBroker(random.Random(0), failure_rate=0)  # noqa: S311 - deterministic
        acked = await _publish_all(db_app, broker)
        await tx1.commit()
        acked = await _publish_all(db_app, broker)
    finally:
        await t1.close()
        await t2.close()
    assert acked == [str(second), str(first)]  # inverted


async def test_with_the_aggregate_row_lock_seq_order_is_commit_order(db_app: DbApp) -> None:
    """THE RULE (every producer today: file_uploads FOR UPDATE): emit an aggregate's events in the transaction that
    holds that aggregate's row lock. A second writer blocks until the first COMMITS, so its INSERT (and seq) comes
    after: seq order == commit order == publish order."""
    url = db_app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://")
    setup = await asyncpg.connect(url)
    await setup.execute("CREATE TABLE IF NOT EXISTS demo_aggregate (id text PRIMARY KEY, version int NOT NULL)")
    await setup.execute("INSERT INTO demo_aggregate VALUES ('agg-y', 1) ON CONFLICT (id) DO UPDATE SET version = 1")
    t1, t2 = await asyncpg.connect(url), await asyncpg.connect(url)
    try:
        tx1, tx2 = t1.transaction(), t2.transaction()
        await tx1.start()
        await t1.execute("UPDATE demo_aggregate SET version = version + 1 WHERE id = 'agg-y'")  # row lock
        second_writer = asyncio.create_task(_locked_write(t2, tx2))  # blocks on the row lock
        await _until_blocked_on_lock(setup)  # poll pg_stat_activity (no fixed sleep)
        assert not second_writer.done()
        first = await t1.fetchval(_INSERT, uuid.uuid4(), "agg-y", json.dumps({"n": 1}))
        await tx1.commit()
        second = await asyncio.wait_for(second_writer, timeout=5)
        acked = await _publish_all(db_app, FakeBroker(random.Random(0), failure_rate=0))  # noqa: S311
    finally:
        await t1.close()
        await t2.close()
        await setup.execute("DROP TABLE IF EXISTS demo_aggregate")
        await setup.close()
    assert first < second and acked == [str(first), str(second)]


async def _until_blocked_on_lock(conn: asyncpg.Connection, within_s: float = 5) -> None:
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        waiting = await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE wait_event_type = 'Lock' AND query LIKE 'UPDATE demo_aggregate%'"
        )
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the second writer never blocked on the aggregate row lock")


async def _locked_write(conn: asyncpg.Connection, tx: Any) -> int:
    await tx.start()
    await conn.execute("UPDATE demo_aggregate SET version = version + 1 WHERE id = 'agg-y'")
    seq: int = await conn.fetchval(_INSERT, uuid.uuid4(), "agg-y", json.dumps({"n": 2}))
    await tx.commit()
    return seq
