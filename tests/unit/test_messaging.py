"""Envelope, retry policy, and the BaseKafkaConsumer template, with no broker (fake publisher)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import orjson
import pytest
from pydantic import ValidationError

from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, ForwardFailedError, InboundRecord, Outcome
from app.messaging.dlq import DeadLetter
from app.messaging.envelope import EventEnvelope, Header, KafkaHeaders, PoisonMessageError, header_value
from app.messaging.retry_policy import NonRetryableError, RetryableError, RetryPolicy, base_topic
from tests.conftest import make_settings

TOPIC = "foodapp.demo.ping.v1"


class FakePublisher:
    """Captures forwarded records instead of sending them to Kafka."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes | None, bytes | None, KafkaHeaders]] = []

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: KafkaHeaders) -> Any:
        self.sent.append((topic, value, key, headers))


class ScriptedConsumer(BaseKafkaConsumer):
    topics = (TOPIC,)
    group_id = "test.group"
    ordering = ConsumerOrdering.COMMUTATIVE

    def __init__(self, publisher: FakePublisher, error: Exception | None = None, **settings: Any) -> None:
        super().__init__(make_settings(**settings), publisher)
        self.error = error
        self.handled: list[str] = []
        self.seen: set[str] = set()

    async def is_duplicate(self, envelope: EventEnvelope) -> bool:
        return str(envelope.event_id) in self.seen

    async def mark_processed(self, envelope: EventEnvelope) -> None:
        self.seen.add(str(envelope.event_id))

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        if self.error is not None:
            raise self.error
        self.handled.append(str(envelope.event_id))


def _envelope() -> EventEnvelope:
    return EventEnvelope.new(
        event_type="DemoPing", aggregate_type="demo", aggregate_id="agg-1", producer="test", payload={"x": 1}
    )


def _record(
    envelope: EventEnvelope | None = None,
    *,
    value: bytes | None = None,
    topic: str = TOPIC,
    headers: KafkaHeaders | None = None,
) -> InboundRecord:
    env = envelope or _envelope()
    return InboundRecord(
        topic=topic,
        partition=0,
        offset=7,
        key=b"agg-1",
        value=value if value is not None else env.to_bytes(),
        headers=headers if headers is not None else env.headers(),
    )


# ---------------------------------------------------------------- envelope
def test_envelope_roundtrip_and_headers() -> None:
    env = _envelope()
    assert EventEnvelope.from_bytes(env.to_bytes()) == env
    assert env.key() == b"agg-1"
    assert header_value(env.headers(), Header.EVENT_ID.value) == str(env.event_id)


@pytest.mark.parametrize("raw", [None, b"", b"{not json", b'{"event_type": "x"}'])
def test_poison_detection(raw: bytes | None) -> None:
    with pytest.raises(PoisonMessageError):
        EventEnvelope.from_bytes(raw)


# ---------------------------------------------------------------- retry policy
def test_retry_tiers_then_dlq() -> None:
    policy = RetryPolicy(max_attempts=4)
    steps = [policy.next_step(TOPIC, attempt, retryable=True) for attempt in (1, 2, 3, 4)]
    assert [s.topic for s in steps] == [f"{TOPIC}.retry.5s", f"{TOPIC}.retry.1m", f"{TOPIC}.retry.10m", f"{TOPIC}.dlq"]
    assert [s.attempt for s in steps[:3]] == [2, 3, 4]
    assert steps[-1].dead_letter
    assert policy.next_step(f"{TOPIC}.retry.1m", 1, retryable=False).topic == f"{TOPIC}.dlq"
    assert base_topic(f"{TOPIC}.retry.10m") == TOPIC


# ---------------------------------------------------------------- consumer template
async def test_processed_then_duplicate_skipped() -> None:
    publisher = FakePublisher()
    consumer = ScriptedConsumer(publisher)
    record = _record()
    assert await consumer.process(record) is Outcome.PROCESSED
    assert await consumer.process(record) is Outcome.DUPLICATE  # redelivery after a crash
    assert len(consumer.handled) == 1
    assert publisher.sent == []


async def test_transient_error_goes_to_next_retry_tier_with_headers() -> None:
    publisher = FakePublisher()
    record = _record()
    outcome = await ScriptedConsumer(publisher, RetryableError("db timeout")).process(record)
    assert outcome is Outcome.RETRY_SCHEDULED
    topic, value, key, headers = publisher.sent[0]
    assert topic == f"{TOPIC}.retry.5s"
    assert (value, key) == (record.value, record.key)  # byte-identical forward
    assert header_value(headers, Header.ATTEMPT.value) == "2"
    assert header_value(headers, Header.ORIGINAL_TOPIC.value) == TOPIC
    assert header_value(headers, Header.NOT_BEFORE.value)
    assert "db timeout" in (header_value(headers, Header.LAST_ERROR.value) or "")


async def test_forwarded_record_drops_stale_trace_context() -> None:
    publisher = FakePublisher()
    env = _envelope()
    stale = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    record = _record(env, headers=[*env.headers(), ("traceparent", stale.encode())])
    await ScriptedConsumer(publisher, RetryableError("x")).process(record)
    _, _, _, headers = publisher.sent[0]
    # The producer instrumentation injects the current span at send time; no stale duplicate may remain.
    assert all(key != "traceparent" for key, _ in headers)


async def test_non_retryable_goes_straight_to_dlq() -> None:
    publisher = FakePublisher()
    outcome = await ScriptedConsumer(publisher, NonRetryableError("bad coupon")).process(_record())
    assert outcome is Outcome.DEAD_LETTERED
    topic, _, _, headers = publisher.sent[0]
    assert topic == f"{TOPIC}.dlq"
    assert DeadLetter.from_headers(headers).reason == "NON_RETRYABLE"


async def test_retries_exhausted_on_last_tier_goes_to_dlq() -> None:
    publisher = FakePublisher()
    env = _envelope()
    headers = [*env.headers(), (Header.ATTEMPT.value, b"4")]
    record = _record(env, topic=f"{TOPIC}.retry.10m", headers=headers)
    assert await ScriptedConsumer(publisher, RetryableError("still down")).process(record) is Outcome.DEAD_LETTERED
    topic, _, _, out_headers = publisher.sent[0]
    assert topic == f"{TOPIC}.dlq"
    dead = DeadLetter.from_headers(out_headers)
    assert (dead.reason, dead.attempt, dead.original_topic) == ("RETRIES_EXHAUSTED", 4, f"{TOPIC}.retry.10m")


async def test_poison_message_dead_lettered_with_original_bytes() -> None:
    publisher = FakePublisher()
    record = _record(value=b"{not json", headers=[])
    assert await ScriptedConsumer(publisher).process(record) is Outcome.DEAD_LETTERED
    topic, value, _, headers = publisher.sent[0]
    assert (topic, value) == (f"{TOPIC}.dlq", b"{not json")
    assert DeadLetter.from_headers(headers).reason == "POISON"


async def test_forward_failure_propagates_so_offset_is_not_committed() -> None:
    class BrokenPublisher(FakePublisher):
        async def publish_raw(
            self, topic: str, *, value: bytes | None, key: bytes | None, headers: KafkaHeaders
        ) -> Any:
            raise ConnectionError("kafka down")

    with pytest.raises(ForwardFailedError):  # the loop then does NOT commit, pauses the partition and retries
        await ScriptedConsumer(BrokenPublisher(), RetryableError("x")).process(_record())


# ---------------------------------------------------------------- hard cap + jittered delays (4a)
def _forwarded(sent: tuple[str, bytes | None, bytes | None, KafkaHeaders]) -> InboundRecord:
    topic, value, key, headers = sent
    return InboundRecord(topic=topic, partition=0, offset=8, key=key, value=value, headers=list(headers))


async def test_failing_message_walks_the_tiers_and_reaches_the_dlq_after_the_hard_cap() -> None:
    publisher = FakePublisher()
    consumer = ScriptedConsumer(publisher, RuntimeError("dependency down"))
    outcomes = [await consumer.process(_record())]
    while outcomes[-1] == Outcome.RETRY_SCHEDULED:
        outcomes.append(await consumer.process(_forwarded(publisher.sent[-1])))
        assert len(outcomes) <= 10, "must terminate"
    assert outcomes == [Outcome.RETRY_SCHEDULED] * 3 + [Outcome.DEAD_LETTERED]  # exactly 4 attempts
    assert [t.rsplit(".", 1)[-1] for t, *_ in publisher.sent] == ["5s", "1m", "10m", "dlq"]


@pytest.mark.parametrize(("suffix", "base_s"), [(".retry.5s", 5), (".retry.1m", 60), (".retry.10m", 600)])
def test_not_before_is_jittered_once_within_20_percent(suffix: str, base_s: int) -> None:
    policy = RetryPolicy(max_attempts=4, jitter=0.2)
    tier = (".retry.5s", ".retry.1m", ".retry.10m").index(suffix)
    delays = []
    for _ in range(300):
        before = datetime.now(UTC)
        step = policy.next_step(TOPIC, tier + 1, retryable=True)
        assert step.topic.endswith(suffix) and step.not_before is not None
        delays.append((step.not_before - before).total_seconds())
    assert min(delays) >= base_s * 0.8 - 0.01 and max(delays) <= base_s * 1.2 + 0.01
    assert max(delays) - min(delays) > base_s * 0.2  # really spread, not a constant offset


def test_delay_scale_compresses_time_for_tests_and_is_refused_in_prod() -> None:
    assert RetryPolicy(delay_scale=0.01, jitter=0).delay_for(".retry.10m").total_seconds() == pytest.approx(6)
    with pytest.raises(ValidationError, match="KAFKA_RETRY_DELAY_SCALE"):
        make_settings(ENV="prod", KAFKA_RETRY_DELAY_SCALE=0.01)


def test_max_attempts_has_a_hard_upper_bound() -> None:
    with pytest.raises(ValidationError):
        make_settings(KAFKA_MAX_ATTEMPTS=50)


# ---------------------------------------------------------------- forwarding keeps the ORIGINAL bytes (4a)
async def test_dlq_receives_original_bytes_unknown_fields_and_headers() -> None:
    raw = orjson.loads(_envelope().to_bytes())
    raw["field_from_a_newer_producer"] = {"keep": "me"}  # unknown to this consumer's model
    value = orjson.dumps(raw)
    headers: KafkaHeaders = [
        ("event_id", raw["event_id"].encode()),
        ("x-custom-tenant", b"tenant-42"),
        ("traceparent", b"00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"),
    ]
    publisher = FakePublisher()
    outcome = await ScriptedConsumer(publisher, NonRetryableError("bad")).process(_record(value=value, headers=headers))
    assert outcome is Outcome.DEAD_LETTERED
    topic, sent_value, key, sent_headers = publisher.sent[0]
    assert topic == f"{TOPIC}.dlq" and sent_value == value and key == b"agg-1"  # byte-identical: nothing lost
    assert ("x-custom-tenant", b"tenant-42") in sent_headers  # original headers kept
    assert (header_value(sent_headers, "x-original-traceparent") or "").startswith("00-0af7651916cd43dd")
    assert header_value(sent_headers, "traceparent") is None  # the instrumentation injects the forwarding span's
    assert DeadLetter.from_headers(sent_headers).reason == "NON_RETRYABLE"


def test_envelope_is_read_lenient_and_write_strict() -> None:
    raw = orjson.loads(_envelope().to_bytes())
    raw["added_in_v2"] = "optional field"
    assert EventEnvelope.from_bytes(orjson.dumps(raw)).event_type == "DemoPing"  # an old consumer still decodes it
    with pytest.raises(ValidationError):
        EventEnvelope(**{**_envelope().model_dump(), "added_in_v2": "x"})  # a producer cannot emit unknown fields


async def test_unsupported_schema_version_goes_to_the_dlq_without_retrying() -> None:
    env = _envelope().model_copy(update={"schema_version": 3})
    publisher = FakePublisher()
    consumer = ScriptedConsumer(publisher)
    assert await consumer.process(_record(env)) is Outcome.DEAD_LETTERED
    assert consumer.handled == [] and len(publisher.sent) == 1
    assert DeadLetter.from_headers(publisher.sent[0][3]).reason == "UNSUPPORTED_SCHEMA"


def test_every_consumer_must_declare_its_ordering() -> None:
    with pytest.raises(TypeError, match="must declare `ordering"):

        class NoOrdering(BaseKafkaConsumer):  # pragma: no cover - never instantiated
            topics = (TOPIC,)
            group_id = "x"

            async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None: ...

    with pytest.raises(TypeError, match="LAST_WRITE_WINS needs a DB-backed consumer"):

        class LwwWithoutDb(BaseKafkaConsumer):  # pragma: no cover
            topics = (TOPIC,)
            group_id = "x"
            ordering = ConsumerOrdering.LAST_WRITE_WINS

            async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None: ...


# ---------------------------------------------------------------------------------------------- shutdown
class _StopRaises:
    """aiokafka during a broker outage: stop() surfaces the CancelledError of its OWN cancelled fetch tasks."""

    async def stop(self) -> None:
        raise asyncio.CancelledError


async def test_shutdown_during_a_broker_outage_does_not_leak_aiokafka_cancellations() -> None:
    from app.messaging.consumer_loop import consumer_loops  # noqa: PLC0415

    loop = consumer_loops(ScriptedConsumer(FakePublisher()))[0]
    loop.kafka = _StopRaises()
    await loop._stop_kafka()  # returns: the cancellation was not aimed at THIS task


async def test_a_real_cancellation_of_the_loop_still_propagates() -> None:
    from app.messaging.consumer_loop import consumer_loops  # noqa: PLC0415

    class _SlowStop:
        async def stop(self) -> None:
            await asyncio.sleep(10)

    loop = consumer_loops(ScriptedConsumer(FakePublisher()))[0]
    loop.kafka = _SlowStop()
    task = asyncio.create_task(loop._stop_kafka())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
