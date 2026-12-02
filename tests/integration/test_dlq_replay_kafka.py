"""DLQ replay + ledger + lag exporter on REAL Kafka (private topic family per test):
dry run then real run (original key / bytes / order per partition, dedupe still applies), re-run skips what was
replayed, crash mid-replay resumes without duplicates, x-replay-count cap, required actor/note, retention window
guard, acknowledge, filters, DLQ depth = ARRIVED rows, lag + oldest-unprocessed age measured from outside."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.consumer_loop import consumer_loops
from app.messaging.dlq import DeadLetterReason, dead_letter_headers
from app.messaging.dlq_replay import ReplayFilters, replay
from app.messaging.envelope import EventEnvelope
from app.messaging.lag_exporter import LagExporter
from app.messaging.producer import EventProducer
from tests.conftest import REQUIRE_KAFKA, DbApp, make_settings
from tests.integration.kafka_support import (
    BOOTSTRAP,
    create_topic_family,
    delete_topics,
    effect_consumer,
    effects,
    ensure_effects_table,
    envelope,
    publish,
    run_id,
    wait_until,
)
from tests.integration.test_outbox_kafka import _end_offsets, _read_since

pytestmark = [pytest.mark.db, pytest.mark.kafka]
ACTOR, NOTE = "oncall@example.com", "scanner outage fixed, replaying"


@pytest.fixture
async def env(db_app: DbApp) -> AsyncIterator[dict[str, Any]]:
    import socket  # noqa: PLC0415

    host, _, port = BOOTSTRAP.partition(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip("Kafka not reachable")
    await ensure_effects_table(db_app.db.admin_url)
    topic = f"foodapp.test.{run_id()}.v1"
    family = await create_topic_family(topic)
    engine = create_async_engine(db_app.db.app_url)
    settings = make_settings(DATABASE_URL=db_app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    try:
        yield {
            "db": db_app.db,
            "topic": topic,
            "settings": settings,
            "factory": async_sessionmaker(engine, expire_on_commit=False),
        }
    finally:
        await engine.dispose()
        await delete_topics(family)


async def dead_letter(
    producer: EventProducer, topic: str, env: EventEnvelope, *, reason: DeadLetterReason, replays: int = 0
) -> None:
    headers = dead_letter_headers(
        env.headers(), original_topic=f"{topic}.retry.10m", attempt=4, reason=reason, error=RuntimeError("down")
    )
    if replays:
        headers.append(("x-replay-count", str(replays).encode()))
    await producer.publish_raw(f"{topic}.dlq", value=env.to_bytes(), key=env.key(), headers=headers)


async def ledger(env: dict[str, Any]) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(env["db"].admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows: list[asyncpg.Record] = await conn.fetch(
            "SELECT kafka_offset, status, replay_count, resolved_by FROM dead_letters WHERE dlq_topic = $1 "
            "ORDER BY kafka_offset",
            f"{env['topic']}.dlq",
        )
        return rows
    finally:
        await conn.close()


async def runs(env: dict[str, Any]) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(env["db"].admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows: list[asyncpg.Record] = await conn.fetch(
            "SELECT actor, note, dry_run, replayed, skipped, offsets FROM dlq_replays ORDER BY started_at"
        )
        return rows
    finally:
        await conn.close()


async def test_dry_run_then_real_run_then_rerun_is_a_no_op(env: dict[str, Any]) -> None:
    run, topic, settings = run_id(), env["topic"], env["settings"]
    events = [envelope(run, n, aggregate=f"{run}-agg") for n in range(3)]  # same key: one partition, ordered
    async with EventProducer(settings) as producer:
        for e in events:
            await dead_letter(producer, topic, e, reason=DeadLetterReason.RETRIES_EXHAUSTED)
        # an event that WAS processed before it was dead-lettered too: the replay must stay a no-op for it
        processed = envelope(run, 99, aggregate=f"{run}-agg")
        cls = effect_consumer(topic=topic, group=f"t-replay-{run}")
        stop = asyncio.Event()
        base = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0]
        task = asyncio.create_task(base.run(stop))
        try:
            await publish(producer, env=processed, topic=topic)

            async def first_effect() -> bool:
                return len(await effects(env["db"].admin_url, run)) == 1

            await wait_until(first_effect, within_s=30)
            await dead_letter(producer, topic, processed, reason=DeadLetterReason.RETRIES_EXHAUSTED)

            primary_start = await _end_offsets(topic)
            dry = await replay(
                settings, env["factory"], producer, ReplayFilters(topic), actor=ACTOR, note=NOTE, dry_run=True
            )
            assert [i.action for i in dry.items] == ["replay"] * 4
            assert await _end_offsets(topic) == primary_start  # a dry run publishes nothing
            assert [r["status"] for r in await ledger(env)] == ["ARRIVED"] * 4

            real = await replay(
                settings, env["factory"], producer, ReplayFilters(topic), actor=ACTOR, note=NOTE, rate_per_s=100
            )
            assert real.replayed == 4
            replayed = await _read_since(topic, primary_start, 4)
            assert [EventEnvelope.from_bytes(r.value).payload["n"] for r in replayed] == [0, 1, 2, 99]  # original order
            assert {r.key for r in replayed} == {f"{run}-agg".encode()}  # original key

            async def all_effects() -> bool:
                return len(await effects(env["db"].admin_url, run)) == 4

            await wait_until(all_effects, within_s=30)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
        rows = await effects(env["db"].admin_url, run)
        assert len(rows) == len({r["event_id"] for r in rows}) == 4  # n=99 was NOT applied twice (dedupe)
        assert [(r["status"], r["replay_count"], r["resolved_by"]) for r in await ledger(env)] == [
            ("REPLAYED", 1, ACTOR)
        ] * 4

        again = await replay(settings, env["factory"], producer, ReplayFilters(topic), actor=ACTOR, note=NOTE)
        assert again.replayed == 0 and {i.action for i in again.items} == {"skip:already replayed"}
    history = await runs(env)
    assert [(r["dry_run"], r["replayed"]) for r in history] == [(True, 0), (False, 4), (False, 0)]
    offsets = json.loads(history[1]["offsets"])  # asyncpg returns jsonb as text
    assert offsets == [f"{topic}.dlq/0/{n}" for n in range(4)]  # exactly the replayed positions, in order
    assert history[1]["actor"] == ACTOR and history[1]["note"] == NOTE


class CrashingPublisher:
    """Real producer that dies (like the script being killed) after `ok` successful publishes."""

    def __init__(self, producer: EventProducer, ok: int) -> None:
        self.producer, self.left = producer, ok

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: Any) -> Any:
        if self.left == 0:
            raise KeyboardInterrupt("replay process killed")
        self.left -= 1
        return await self.producer.publish_raw(topic, value=value, key=key, headers=headers)


async def test_crash_mid_replay_resumes_without_replaying_twice(env: dict[str, Any]) -> None:
    run, topic, settings = run_id(), env["topic"], env["settings"]
    async with EventProducer(settings) as producer:
        for n in range(4):
            await dead_letter(producer, topic, envelope(run, n), reason=DeadLetterReason.NON_RETRYABLE)
        start = await _end_offsets(topic)
        with pytest.raises(KeyboardInterrupt):
            await replay(
                settings,
                env["factory"],
                CrashingPublisher(producer, ok=2),
                ReplayFilters(topic),
                actor=ACTOR,
                note=NOTE,
                rate_per_s=0,
            )
        resumed = await replay(
            settings, env["factory"], producer, ReplayFilters(topic), actor=ACTOR, note=NOTE, rate_per_s=0
        )
    assert resumed.replayed == 2 and sum(i.action.startswith("skip:already") for i in resumed.items) == 2
    on_primary = await _read_since(topic, start, 4)
    assert sorted(EventEnvelope.from_bytes(r.value).payload["n"] for r in on_primary) == [0, 1, 2, 3]  # each once


async def test_guards_filters_cap_and_acknowledge(env: dict[str, Any]) -> None:
    run, topic, settings = run_id(), env["topic"], env["settings"]
    target = envelope(run, 1)
    async with EventProducer(settings) as producer:
        await dead_letter(producer, topic, target, reason=DeadLetterReason.POISON)
        await dead_letter(producer, topic, envelope(run, 2), reason=DeadLetterReason.RETRIES_EXHAUSTED)
        await dead_letter(producer, topic, envelope(run, 3), reason=DeadLetterReason.RETRIES_EXHAUSTED, replays=3)
        with pytest.raises(ValueError, match="--note"):
            await replay(settings, env["factory"], producer, ReplayFilters(topic), actor=ACTOR, note=" ")
        too_old = datetime.now(UTC) - timedelta(days=settings.DEDUPE_RETENTION_DAYS + 1)
        with pytest.raises(ValueError, match="dedupe retention"):
            await replay(
                settings, env["factory"], producer, ReplayFilters(topic, since=too_old), actor=ACTOR, note=NOTE
            )

        by_id = await replay(
            settings,
            env["factory"],
            producer,
            ReplayFilters(topic, event_ids=frozenset({str(target.event_id)})),
            actor=ACTOR,
            note=NOTE,
            dry_run=True,
        )
        assert [i.event_id for i in by_id.items] == [str(target.event_id)]
        by_reason = await replay(
            settings,
            env["factory"],
            producer,
            ReplayFilters(topic, error_reason="RETRIES_EXHAUSTED"),
            actor=ACTOR,
            note=NOTE,
            dry_run=True,
        )
        assert len(by_reason.items) == 2
        assert by_reason.items[1].action.startswith("skip:replayed 3x")  # x-replay-count cap

        exporter = LagExporter(settings, {}, env["factory"])
        await exporter.sample()
        depth = REGISTRY.get_sample_value("kafka_dlq_depth", {"topic": f"{topic}.dlq"})
        assert depth == 3  # all ARRIVED

        acked = await replay(
            settings,
            env["factory"],
            producer,
            ReplayFilters(topic, error_reason="POISON"),
            actor=ACTOR,
            note="bad payload from a bug, fixed upstream",
            acknowledge=True,
        )
        assert [i.action for i in acked.items] == ["acknowledged"]
        await exporter.sample()
        assert REGISTRY.get_sample_value("kafka_dlq_depth", {"topic": f"{topic}.dlq"}) == 2  # arrived - acknowledged


async def test_lag_exporter_measures_from_the_outside(env: dict[str, Any]) -> None:
    run, topic, settings = run_id(), env["topic"], env["settings"]
    group = f"t-lag-{run}"
    exporter = LagExporter(settings, {group: (topic,)}, env["factory"])
    async with EventProducer(settings) as producer:
        for n in range(5):
            await publish(producer, env=envelope(run, n), topic=topic)
        lags = await exporter.sample()  # nobody consumes yet
        assert sum(item.lag for item in lags) == 5
        assert max(item.oldest_age_s for item in lags) > 0
        cls = effect_consumer(topic=topic, group=group)
        stop = asyncio.Event()
        task = asyncio.create_task(consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0].run(stop))
        try:

            async def caught_up() -> bool:
                return sum(item.lag for item in await exporter.sample()) == 0

            await wait_until(caught_up, within_s=40, every_s=0.5)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
    final = await exporter.sample()
    assert all(item.oldest_age_s == 0 for item in final)
    labels = {"group": group, "topic": topic, "partition": str(final[0].tp.partition)}
    assert REGISTRY.get_sample_value("kafka_consumer_lag", labels) == 0
