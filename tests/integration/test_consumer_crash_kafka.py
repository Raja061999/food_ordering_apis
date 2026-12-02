"""Phase 4a crash tests on REAL Kafka and a REAL process:
- `kill -9` a worker AFTER its DB side effect committed and BEFORE the Kafka offset commit: the redelivery is a
  DUPLICATE (processed_events), so the effect happens exactly once;
- restart the Kafka BROKER mid-consume: every message is applied exactly once after recovery.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.consumer_loop import consumer_loops
from app.messaging.producer import EventProducer
from tests.conftest import REQUIRE_KAFKA, DbApp, make_settings
from tests.integration.kafka_support import (
    BOOTSTRAP,
    ROOT,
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

pytestmark = [pytest.mark.db, pytest.mark.kafka]


@pytest.fixture
async def env(db_app: DbApp, tmp_path: Path) -> AsyncIterator[dict[str, Any]]:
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
    try:
        yield {"db": db_app.db, "topic": topic, "tmp": tmp_path, "factory": async_sessionmaker(engine)}
    finally:
        await engine.dispose()
        await delete_topics(family)


async def _broker_ready() -> bool:
    from aiokafka.admin import AIOKafkaAdminClient  # noqa: PLC0415

    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP, client_id="t-ready", request_timeout_ms=3000)
    try:
        await admin.start()
        await admin.list_topics()
        return True
    except Exception:  # noqa: BLE001 - not ready yet
        return False
    finally:
        await admin.close()


async def _processed(admin_url: str, consumer: str) -> int:
    import asyncpg  # noqa: PLC0415

    conn = await asyncpg.connect(admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        return int(await conn.fetchval("SELECT count(*) FROM processed_events WHERE consumer = $1", consumer))
    finally:
        await conn.close()


async def test_kill_9_after_the_side_effect_before_the_commit_gives_exactly_once(env: dict[str, Any]) -> None:
    run, topic = run_id(), env["topic"]
    group, marker = f"t-crash-{run}", env["tmp"] / "committed.marker"
    worker = subprocess.Popen(  # noqa: S603, ASYNC220 - a REAL process we can SIGKILL; fixed argv
        [sys.executable, "-m", "tests.integration.crash_worker", env["db"].app_url, topic, group, str(marker)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = make_settings(DATABASE_URL=env["db"].app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    try:
        async with EventProducer(settings) as producer:
            event = envelope(run, 1)
            await publish(producer, env=event, topic=topic)

            async def side_effect_committed() -> bool:
                return marker.exists() and len(await effects(env["db"].admin_url, run)) == 1

            await wait_until(side_effect_committed, within_s=40)
        assert worker.poll() is None  # alive, blocked before the offset commit
        worker.send_signal(signal.SIGKILL)  # kill -9: no cleanup, no commit, no graceful leave
        assert worker.wait(timeout=10) == -signal.SIGKILL
    finally:
        if worker.poll() is None:
            worker.kill()

    # A new member of the SAME group gets the uncommitted record again ...
    async def slow_down(_: Any) -> None:
        await asyncio.sleep(0.25)  # 40 x 0.25 s >= 10 s of consumption: the restart lands IN THE MIDDLE

    cls = effect_consumer(topic=topic, group=group, on_committed=slow_down)
    before = REGISTRY.get_sample_value("kafka_consumer_outcomes_total", {"group": group, "outcome": "DUPLICATE"}) or 0
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        loop = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0]
        task = asyncio.create_task(loop.run(stop))

        async def redelivered_as_duplicate() -> bool:
            value = REGISTRY.get_sample_value("kafka_consumer_outcomes_total", {"group": group, "outcome": "DUPLICATE"})
            return (value or 0) > before

        try:
            await wait_until(redelivered_as_duplicate, within_s=40)  # session timeout of the dead member, then join
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
    # ... and the effect happened exactly once.
    assert [str(r["event_id"]) for r in await effects(env["db"].admin_url, run)] == [str(event.event_id)]
    assert await _processed(env["db"].admin_url, group) == 1
    print(f"\n  kill -9 after commit of the side effect: effects={1}, redelivery outcome=DUPLICATE")  # noqa: T201


def _kafka_container() -> str | None:
    if shutil.which("docker") is None:
        return None
    name = os.environ.get("KAFKA_CONTAINER")
    if name:
        return name
    found = subprocess.run(  # noqa: S603
        ["docker", "ps", "--filter", f"publish={BOOTSTRAP.rsplit(':', 1)[-1]}", "--format", "{{.Names}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    return found[0] if found else None


@pytest.mark.timeout(240)
async def test_broker_restart_mid_consume_applies_every_message_exactly_once(env: dict[str, Any]) -> None:
    container = _kafka_container()
    if container is None:
        if REQUIRE_KAFKA:
            pytest.fail("REQUIRE_KAFKA=1 but the Kafka container cannot be found (set KAFKA_CONTAINER)")
        pytest.skip("Kafka container not found (docker CLI)")
    run, topic, total = run_id(), env["topic"], 40
    group = f"t-restart-{run}"

    async def slow_down(_: Any) -> None:
        await asyncio.sleep(0.25)  # 40 x 0.25 s >= 10 s of consumption: the restart lands IN THE MIDDLE

    cls = effect_consumer(topic=topic, group=group, on_committed=slow_down)
    settings = make_settings(DATABASE_URL=env["db"].app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    async with EventProducer(settings) as producer:
        for n in range(total):
            await publish(producer, env=envelope(run, n), topic=topic)
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        cls.max_records = 2  # small batches: the restart lands in the middle of consumption
        loop = consumer_loops(cls(settings, producer, session_factory=env["factory"]))[0]
        task = asyncio.create_task(loop.run(stop))
        try:

            async def some_applied() -> bool:
                return len(await effects(env["db"].admin_url, run)) >= 6

            await wait_until(some_applied, within_s=60)
            restart = await asyncio.create_subprocess_exec("docker", "restart", container)
            assert await restart.wait() == 0
            at_restart = len(await effects(env["db"].admin_url, run))
            assert at_restart < total, "the restart must land mid-consume to test anything"

            async def all_applied() -> bool:
                return len(await effects(env["db"].admin_url, run)) >= total

            await wait_until(all_applied, within_s=150, every_s=0.5)
            # `docker restart` returns when the container is up, not when the broker accepts clients: make sure it
            # does before teardown deletes the topics
            await wait_until(_broker_ready, within_s=60, every_s=0.5)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=60)
    rows = await effects(env["db"].admin_url, run)
    assert len(rows) == total == len({r["event_id"] for r in rows})  # all applied, none twice
    print(f"\n  broker restarted mid-consume: {len(rows)}/{total} applied exactly once")  # noqa: T201
