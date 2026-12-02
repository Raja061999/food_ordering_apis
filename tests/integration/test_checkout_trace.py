"""
SPEC 2.11 acceptance: ONE checkout = ONE trace, through the REAL broker:
  checkout (API side, root span) -> payment adapter (payment.create_intent) -> [the provider's notification, a
  different request, continues the CHECKOUT's trace via the intent's stored carrier] -> outbox publish -> Kafka
  (traceparent header, aiokafka instrumentation) -> payments consumer (process span) -> saga placement ->
  OrderPlaced outbox row (carries the same trace id) -> outbox publish -> Kafka.
Uses a recording TracerProvider with an in-memory exporter (tests run with OTEL disabled otherwise).
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from aiokafka import AIOKafkaConsumer
from opentelemetry import trace
from opentelemetry.instrumentation.aiokafka import AIOKafkaInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.payment_methods import PaymentMethod
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox_publisher import OutboxPublisher
from app.messaging.producer import EventProducer
from app.modules.checkout.facade import CheckoutFacade
from app.modules.flags.service import FlagService
from app.modules.payments.consumer import PaymentEventsConsumer
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import buyer, ready_shop, shown_hash
from tests.integration.payment_support import NoPublisher
from tests.integration.test_outbox_kafka import BOOTSTRAP, _drain, _end_offsets, _kafka_reachable

pytestmark = [pytest.mark.db, pytest.mark.kafka]
__all__ = ["_kafka_reachable"]  # autouse: fails under REQUIRE_KAFKA=1 when the broker is down


async def _one_record(start: dict[Any, int]) -> Any:
    """The single record produced after `start` (the real broker, read with the instrumented client)."""
    reader = AIOKafkaConsumer(bootstrap_servers=BOOTSTRAP, enable_auto_commit=False)
    await reader.start()
    try:
        reader.assign(list(start))
        for tp, offset in start.items():
            reader.seek(tp, offset)
        records: list[Any] = []
        while not records:
            for recs in (await reader.getmany(timeout_ms=1000)).values():
                records.extend(recs)
    finally:
        await reader.stop()
    (record,) = records
    return record


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):  # already set in this process (OTel allows it once): reuse it
        provider = current
    else:
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    AIOKafkaInstrumentor().instrument(tracer_provider=provider)
    try:
        yield exporter
    finally:
        AIOKafkaInstrumentor().uninstrument()
        processor.shutdown()


async def test_one_online_checkout_is_one_trace_across_kafka(db_app: DbApp, spans: InMemorySpanExporter) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, "+919876543201", (s.biryani_small, 1))
    shown = await shown_hash(db_app, b)
    settings = make_settings(DATABASE_URL=db_app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    engine = create_async_engine(db_app.db.app_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = fakeredis.aioredis.FakeRedis(server=db_app.redis_server)
    container = SimpleNamespace(
        settings=settings,
        session_factory=factory,
        redis=redis,
        flags=FlagService(settings, factory, redis),
        payment_gateway=None,
    )
    tracer = trace.get_tracer("test")
    consumer: PaymentEventsConsumer | None = None
    try:
        # 1. the checkout request (root span)
        with tracer.start_as_current_span("POST /checkout") as root:
            status, body = await CheckoutFacade(container).checkout(  # type: ignore[arg-type]
                b.customer_id,
                "key-trace-000001",
                address_id=None,
                payment_method=PaymentMethod.ONLINE,
                pricing_hash=shown,
            )
        assert status == 202, body
        trace_id = root.get_span_context().trace_id
        # 2. the provider's notification: a DIFFERENT request (no active span), continuing the checkout's trace
        ref = str(body["data"]["payment"]["pay_url"]).rsplit("/", 1)[-1]
        await db_app.client.post(f"/debug/mock-gateway/intents/{ref}/succeed")  # mock ledger + notification
        assert await db_val(db_app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'PaymentCaptured'") == 1
        start = await _end_offsets(Topic.PAYMENTS_EVENTS.value)
        async with EventProducer(settings) as producer:
            assert await _drain(OutboxPublisher(factory, producer, settings)) == 1
        # 3. consume the REAL record from the broker with the real consumer template
        consumer = PaymentEventsConsumer(settings, NoPublisher(), session_factory=factory)
        record = await _one_record(start)
        assert await consumer.process(InboundRecord.from_kafka(record)) == Outcome.PROCESSED
        assert await db_val(db_app.db, "SELECT state FROM checkout_sagas") == "COMPLETED"
        placed = (await db_rows(db_app.db, "SELECT headers FROM outbox_events WHERE event_type = 'OrderPlaced'"))[0]
    finally:
        if container.payment_gateway is not None:  # set by the facade: it owns the mock provider's pool
            await container.payment_gateway.aclose()
        if consumer is not None:
            await consumer.gateway.aclose()
        await engine.dispose()

    finished = spans.get_finished_spans()
    by_name = {sp.name: sp for sp in finished if sp.context.trace_id == trace_id}
    assert "payment.create_intent" in by_name  # the adapter call, under the checkout
    assert f"outbox publish {Topic.PAYMENTS_EVENTS.value}" in by_name  # the notification's publish
    assert f"process {Topic.PAYMENTS_EVENTS.value}" in by_name  # the consumer, after Kafka
    trace_hex = f"{trace_id:032x}"
    assert trace_hex in str(placed["headers"])  # OrderPlaced (written by the consumer) carries the same trace
    print(f"\none trace {trace_hex}: {sorted(by_name)}")  # noqa: T201
