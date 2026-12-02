"""Phase 4a delay consumer + loop on REAL Kafka (time compressed with KAFKA_RETRY_DELAY_SCALE): the retry ladder with
timestamps, a not-due partition paused while others flow, polling continues while paused (no rebalance past
max.poll.interval.ms), forward failure -> pause + no commit, rebalance during a pause loses nothing, LAST_WRITE_WINS
reordering, poison bytes. No fixed sleeps: every wait polls with a timeout."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiokafka import AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.base_consumer import ConsumerOrdering
from app.messaging.consumer_loop import ConsumerLoop, consumer_loops
from app.messaging.dlq import DeadLetter
from app.messaging.envelope import Header
from app.messaging.producer import EventProducer
from app.messaging.retry_policy import NonRetryableError, RetryableError
from tests.conftest import REQUIRE_KAFKA, DbApp, make_settings
from tests.integration.kafka_support import (
    BOOTSTRAP,
    Attempt,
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
SCALE = 0.01  # 5 s -> 50 ms, 1 m -> 600 ms, 10 m -> 6 s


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
    engine = create_async_engine(db_app.db.app_url)
    topic = f"foodapp.test.{run_id()}.v1"
    family = await create_topic_family(topic)
    try:
        yield {"db": db_app.db, "factory": async_sessionmaker(engine, expire_on_commit=False), "topic": topic}
    finally:
        await engine.dispose()
        await delete_topics(family)


def topic_of(env: dict[str, Any]) -> str:
    return str(env["topic"])


def settings_for(app_url: str, **overrides: Any) -> Any:
    return make_settings(
        DATABASE_URL=app_url,
        KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP,
        KAFKA_RETRY_DELAY_SCALE=SCALE,
        **overrides,
    )


async def run_loops(loops: list[ConsumerLoop], stop: asyncio.Event) -> list[asyncio.Task[None]]:
    return [asyncio.create_task(loop.run(stop)) for loop in loops]


async def shutdown(stop: asyncio.Event, tasks: list[asyncio.Task[None]]) -> None:
    stop.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)


async def committed(group: str, topic: str) -> dict[int, int]:
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    try:
        offsets = await admin.list_consumer_group_offsets(group)
    finally:
        await admin.close()
    return {tp.partition: meta.offset for tp, meta in offsets.items() if tp.topic.startswith(topic)}


# ---------------------------------------------------------------- the ladder
async def test_retry_ladder_honours_not_before_then_dead_letters(env: dict[str, Any]) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    attempts: list[Attempt] = []
    cls = effect_consumer(
        topic=T, group=f"t-ladder-{run}", fail=lambda e, r: RetryableError("dependency down"), log=attempts
    )
    settings = settings_for(env["db"].app_url)
    dlq_start = await _end_offsets(f"{T}.dlq")
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        consumer = cls(settings, producer, session_factory=env["factory"])
        tasks = await run_loops(consumer_loops(consumer), stop)
        try:
            await publish(producer, topic=T, env=envelope(run, 1))
            await wait_until(lambda: _has(attempts, 4), within_s=40)
        finally:
            await shutdown(stop, tasks)
    ladder = [a for a in attempts if a[4] == "1"]
    assert [(a[1].removeprefix(T) or "(primary)", a[2]) for a in ladder] == [
        ("(primary)", 1),
        (".retry.5s", 2),
        (".retry.1m", 3),
        (".retry.10m", 4),
    ]
    print("\n  attempt  topic                         processed at (UTC)      x-not-before            early?")  # noqa: T201
    for when, topic, attempt, not_before, _ in ladder:
        at = datetime.fromtimestamp(when, UTC)
        early = not_before is not None and at < datetime.fromisoformat(not_before) - timedelta(milliseconds=5)
        print(f"  {attempt:>7}  {topic:<28}  {at.isoformat(timespec='milliseconds')}  {not_before or '-':<22}  {early}")  # noqa: T201
        assert not early, "a retry-tier record was processed before its x-not-before"
    gaps = [ladder[i + 1][0] - ladder[i][0] for i in range(3)]
    for gap, base in zip(gaps, (5, 60, 600), strict=True):  # each tier waited its (scaled) delay, +-20 % jitter
        assert base * SCALE * 0.8 - 0.05 <= gap <= base * SCALE * 1.2 + 1.5, gaps
    dead = [r for r in await _read_since(f"{T}.dlq", dlq_start, 1) if r.key == f"{run}-agg-1".encode()]
    assert len(dead) == 1 and DeadLetter.from_headers(list(dead[0].headers)).reason == "RETRIES_EXHAUSTED"


async def _has(attempts: list[Attempt], n: int) -> bool:
    return len(attempts) >= n


# ---------------------------------------------------------------- pause: other partitions flow, polling continues
async def test_paused_partition_does_not_block_others_and_no_rebalance_past_max_poll_interval(
    env: dict[str, Any],
) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    cls = effect_consumer(topic=T, group=f"t-pause-{run}")
    settings = settings_for(env["db"].app_url, KAFKA_MAX_POLL_INTERVAL_MS=3000)  # paused for 6 s > 3 s
    stop = asyncio.Event()
    raw = AIOKafkaProducer(bootstrap_servers=BOOTSTRAP)
    await raw.start()
    async with EventProducer(settings) as producer:
        consumer = cls(settings, producer, session_factory=env["factory"])
        tier = consumer_loops(consumer)[3]  # the .retry.10m delay loop
        tasks = await run_loops([tier], stop)
        try:
            await wait_until(lambda: _assigned(tier), within_s=20)
            later = (datetime.now(UTC) + timedelta(seconds=6)).isoformat()
            now = datetime.now(UTC).isoformat()
            for partition, not_before, n in ((0, later, 1), (1, now, 2)):
                env_ = envelope(run, n)
                await raw.send_and_wait(
                    f"{T}.retry.10m",
                    value=env_.to_bytes(),
                    key=env_.key(),
                    partition=partition,
                    headers=[
                        *env_.headers(),
                        (Header.ATTEMPT.value, b"4"),
                        (Header.NOT_BEFORE.value, not_before.encode()),
                    ],
                )
            await wait_until(lambda: _effect_count(env, run, 1), within_s=5)  # the due record flowed at once
            assert [r["aggregate_id"] for r in await effects(env["db"].admin_url, run)] == [f"{run}-agg-2"]
            polls_while_paused = tier.polls
            await wait_until(lambda: _effect_count(env, run, 2), within_s=15)  # then the paused one, when due
            assert tier.polls - polls_while_paused >= 5  # kept polling while the partition was paused
            assert tier.rebalances == 0  # paused 6 s with max.poll.interval 3 s: still the same member
        finally:
            await shutdown(stop, tasks)
            await raw.stop()
    print(f"\n  polls during the 6 s pause: {tier.polls - polls_while_paused}, rebalances: {tier.rebalances}")  # noqa: T201


async def _assigned(loop: ConsumerLoop) -> bool:
    return loop.kafka is not None and bool(loop.kafka.assignment())


async def _effect_count(env: dict[str, Any], run: str, n: int) -> bool:
    return len(await effects(env["db"].admin_url, run)) >= n


# ---------------------------------------------------------------- forward failure
class FlakyForwarder:
    """Wraps the real producer: the first `fail` forwards raise (broker unreachable for the DLQ / tier)."""

    def __init__(self, producer: EventProducer, fail: int) -> None:
        self.producer, self.left, self.failures, self.successes = producer, fail, 0, 0

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: Any) -> Any:
        if self.left > 0:
            self.left -= 1
            self.failures += 1
            raise ConnectionError("broker unreachable")
        self.successes += 1
        return await self.producer.publish_raw(topic, value=value, key=key, headers=headers)


async def test_failed_forward_pauses_and_never_commits_until_it_succeeds(env: dict[str, Any]) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    group = f"t-fwd-{run}"
    cls = effect_consumer(topic=T, group=group, fail=lambda e, r: NonRetryableError("bad data"))
    settings = settings_for(env["db"].app_url, KAFKA_FORWARD_FAILURE_BACKOFF_S=0.3)
    dlq_start = await _end_offsets(f"{T}.dlq")
    before = REGISTRY.get_sample_value("kafka_consumer_forward_failures_total", {"group": group, "topic": T}) or 0
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        flaky = FlakyForwarder(producer, fail=2)
        consumer = cls(settings, flaky, session_factory=env["factory"])
        base = consumer_loops(consumer)[0]
        tasks = await run_loops([base], stop)
        try:
            await wait_until(lambda: _assigned(base), within_s=20)
            await publish(producer, topic=T, env=envelope(run, 1, aggregate=f"{run}-fwd"))
            await wait_until(lambda: _forward_failed(flaky, 1), within_s=10)
            committed_during_failure = await committed(group, T)  # nothing (or the previous position) committed
            await wait_until(lambda: _forward_ok(flaky), within_s=10)
            await wait_until(lambda: _committed_moved(group, T, committed_during_failure), within_s=10)
        finally:
            await shutdown(stop, tasks)
    assert flaky.failures == 2 and flaky.successes == 1
    dead = [r for r in await _read_since(f"{T}.dlq", dlq_start, 1) if r.key == f"{run}-fwd".encode()]
    assert len(dead) == 1  # exactly one copy reached the DLQ
    after = REGISTRY.get_sample_value("kafka_consumer_forward_failures_total", {"group": group, "topic": T}) or 0
    assert after - before == 2


async def _forward_failed(flaky: FlakyForwarder, n: int) -> bool:
    return flaky.failures >= n


async def _forward_ok(flaky: FlakyForwarder) -> bool:
    return flaky.successes >= 1


async def _committed_moved(group: str, topic: str, before: dict[int, int]) -> bool:
    return await committed(group, topic) != before


# ---------------------------------------------------------------- rebalance during a pause
async def test_rebalance_while_paused_loses_nothing_and_processes_once(env: dict[str, Any]) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    cls = effect_consumer(topic=T, group=f"t-rebal-{run}")
    settings = settings_for(env["db"].app_url)
    stop = asyncio.Event()
    raw = AIOKafkaProducer(bootstrap_servers=BOOTSTRAP)
    await raw.start()
    async with EventProducer(settings) as producer:
        first = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[3]
        tasks = await run_loops([first], stop)
        try:
            await wait_until(lambda: _assigned(first), within_s=20)
            due = (datetime.now(UTC) + timedelta(seconds=4)).isoformat().encode()
            for partition in (0, 1, 2):
                env_ = envelope(run, partition)
                await raw.send_and_wait(
                    f"{T}.retry.10m",
                    value=env_.to_bytes(),
                    key=env_.key(),
                    partition=partition,
                    headers=[*env_.headers(), (Header.ATTEMPT.value, b"4"), (Header.NOT_BEFORE.value, due)],
                )
            await wait_until(lambda: _paused(first, 3), within_s=10)  # every partition paused on its head
            second = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[3]
            tasks += await run_loops([second], stop)  # joins the SAME group: rebalance while paused
            await wait_until(lambda: _rebalanced(first), within_s=20)
            await wait_until(lambda: _effect_count(env, run, 3), within_s=20)
        finally:
            await shutdown(stop, tasks)
            await raw.stop()
    rows = await effects(env["db"].admin_url, run)
    assert sorted(r["aggregate_id"] for r in rows) == sorted(f"{run}-agg-{p}" for p in (0, 1, 2))  # each once


async def _paused(loop: ConsumerLoop, n: int) -> bool:
    return len(loop.paused_until) >= n


async def _rebalanced(loop: ConsumerLoop) -> bool:
    return loop.rebalances >= 1


# ---------------------------------------------------------------- ordering
@pytest.mark.parametrize(
    ("mode", "applied_versions"),
    [(ConsumerOrdering.LAST_WRITE_WINS, [2]), (ConsumerOrdering.COMMUTATIVE, [2, 1])],
)
async def test_reordered_events_last_write_wins_skips_stale_commutative_applies_all(
    env: dict[str, Any], mode: ConsumerOrdering, applied_versions: list[int]
) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    group = f"t-order-{mode.value.lower()}-{run}"
    cls = effect_consumer(topic=T, group=group, ordering_mode=mode)
    settings = settings_for(env["db"].app_url)
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        consumer = cls(settings, producer, session_factory=env["factory"])
        base = consumer_loops(consumer)[0]
        tasks = await run_loops([base], stop)
        try:
            aggregate = f"{run}-order"
            await publish(
                producer, topic=T, env=envelope(run, 2, aggregate=aggregate, version=2)
            )  # v2 arrives first ...
            await publish(
                producer, topic=T, env=envelope(run, 1, aggregate=aggregate, version=1)
            )  # ... then the older v1
            await wait_until(lambda: _processed_events(env, group, 2), within_s=20)
        finally:
            await shutdown(stop, tasks)
    assert [r["version"] for r in await effects(env["db"].admin_url, run)] == applied_versions
    stale = REGISTRY.get_sample_value("kafka_consumer_stale_total", {"consumer": group}) or 0
    assert stale == (1 if mode is ConsumerOrdering.LAST_WRITE_WINS else 0)


async def _processed_events(env: dict[str, Any], consumer: str, n: int) -> bool:
    import asyncpg  # noqa: PLC0415

    conn = await asyncpg.connect(env["db"].admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        return int(await conn.fetchval("SELECT count(*) FROM processed_events WHERE consumer = $1", consumer)) >= n
    finally:
        await conn.close()


# ---------------------------------------------------------------- poison
async def test_poison_bytes_go_straight_to_the_dlq_without_retries(env: dict[str, Any]) -> None:
    T = topic_of(env)  # noqa: N806 - this test's private topic family
    run = run_id()
    cls = effect_consumer(topic=T, group=f"t-poison-{run}")
    settings = settings_for(env["db"].app_url)
    dlq_start, tier_start = await _end_offsets(f"{T}.dlq"), await _end_offsets(f"{T}.retry.5s")
    stop = asyncio.Event()
    key = f"poison-{run}".encode()
    async with EventProducer(settings) as producer:
        base = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0]
        tasks = await run_loops([base], stop)
        try:
            await producer.publish_raw(T, value=b"\x00\xffnot json", key=key, headers=[])

            async def dead_lettered() -> bool:
                return await _end_offsets(f"{T}.dlq") != dlq_start

            await wait_until(dead_lettered, within_s=20)
        finally:
            await shutdown(stop, tasks)
    dead = [r for r in await _read_since(f"{T}.dlq", dlq_start, 1) if r.key == key]
    assert len(dead) == 1 and dead[0].value == b"\x00\xffnot json"  # original bytes preserved
    assert DeadLetter.from_headers(list(dead[0].headers)).reason == "POISON"
    assert await _end_offsets(f"{T}.retry.5s") == tier_start  # no retry loop for undecodable bytes


# ---------------------------------------------------------------- startup guards
async def test_consumer_refuses_a_retry_tier_with_too_short_retention(env: dict[str, Any]) -> None:
    from aiokafka.admin import AIOKafkaAdminClient  # noqa: PLC0415
    from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType  # noqa: PLC0415

    from app.messaging.topic_check import TopicConfigError, check_topics  # noqa: PLC0415

    T = topic_of(env)  # noqa: N806
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    try:  # someone "tuned" the 1-minute tier down to one hour
        await admin.alter_configs(
            [ConfigResource(ConfigResourceType.TOPIC, f"{T}.retry.1m", {"retention.ms": "3600000"})]
        )

        async def change_visible() -> bool:  # config changes propagate asynchronously on the broker
            return any("retry.1m" in p.topic for p in await check_topics(admin, [f"{T}.retry.1m"]))

        await wait_until(change_visible, within_s=20, every_s=0.2)
    finally:
        await admin.close()
    cls = effect_consumer(topic=T, group=f"t-guard-{run_id()}")
    settings = settings_for(env["db"].app_url)
    async with EventProducer(settings) as producer:
        loop = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0]
        with pytest.raises(TopicConfigError, match=r"retry\.1m: retention.ms=3600000 < 86400000"):
            await asyncio.wait_for(loop.run(asyncio.Event()), timeout=20)  # bounded: never hangs if it did not raise


async def test_app_role_caps_idle_transactions(env: dict[str, Any]) -> None:
    async with env["factory"]() as session:
        from sqlalchemy import text  # noqa: PLC0415

        value = (await session.execute(text("SHOW idle_in_transaction_session_timeout"))).scalar_one()
    assert value not in ("0", "0ms")  # a transaction held across slow work fails loudly (food_app: 30 s)
