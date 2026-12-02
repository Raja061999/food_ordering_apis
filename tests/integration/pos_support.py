"""
PURPOSE:    Shared setup for the 7c POS tests: a kitchen-ready shop (7a support: manager, kitchen manager, cashier, a
            chef) plus a second cashier, and the POS calls with the API's body shapes. 7c-2: a sent bill, payments,
            the invoicing consumer driven over the outbox without a broker, wallet funding.
LAYER:      tests
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.wallet import EntryKind
from app.core.db import build_session_factory
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.invoices.consumer import InvoicingConsumer
from app.modules.wallet.ledger import Ledger
from tests.conftest import DbApp, make_settings
from tests.integration.coupon_support import ADMIN
from tests.integration.kitchen_support import Kitchen, Staff, kitchen, staff
from tests.integration.payment_support import NoPublisher

_keys = itertools.count(1)


def key() -> str:
    """A fresh client key per tap."""
    return f"tap-{next(_keys):06d}-{uuid.uuid4().hex[:8]}"


@dataclass
class Pos:
    k: Kitchen
    cashier2: Staff

    @property
    def app(self) -> DbApp:
        return self.k.app

    def url(self, path: str = "", outlet: str | None = None) -> str:
        return f"{ADMIN}/outlets/{outlet or self.k.outlet}/pos{path}"

    async def call(
        self, verb: str, path: str, who: Staff, expect: int = 200, outlet: str | None = None, **json: Any
    ) -> Any:
        resp: httpx.Response = await self.app.client.request(
            verb, self.url(path, outlet), headers=who.headers, json=json if verb not in ("GET", "DELETE") else None
        )
        assert resp.status_code == expect, resp.text
        body = resp.json()
        return body["data"] if expect < 300 else body["errors"][0]

    async def shift(self, who: Staff, float_paise: int = 200_000) -> dict[str, Any]:
        data: dict[str, Any] = await self.call("POST", "/shifts", who, 201, opening_float_paise=float_paise)
        return data

    async def bill(self, who: Staff, fulfilment: str = "TAKEAWAY", **extra: Any) -> dict[str, Any]:
        data: dict[str, Any] = await self.call("POST", "/bills", who, 201, fulfilment=fulfilment, **extra)
        return data

    async def add(self, bill: dict[str, Any], who: Staff, variant: str, qty: int = 1, **kw: Any) -> dict[str, Any]:
        data: dict[str, Any] = await self.call(
            "POST", f"/bills/{bill['id']}/items", who, kw.pop("expect", 200), variant_id=variant, qty=qty, **kw
        )
        return data

    async def sent(self, who: Staff, *lines: tuple[str, int], **extra: Any) -> dict[str, Any]:
        """Open -> add the lines -> send: the SENT bill (with its order)."""
        bill = await self.bill(who, **extra)
        for variant, qty in lines:
            bill = await self.add(bill, who, variant, qty)
        data: dict[str, Any] = await self.call("POST", f"/bills/{bill['id']}/send", who)
        return data

    async def pay(
        self, bill: dict[str, Any], who: Staff, method: str, expect: int = 200, **body: Any
    ) -> dict[str, Any]:
        body.setdefault("client_key", key())
        data: dict[str, Any] = await self.call(
            "POST", f"/bills/{bill['id']}/payments", who, expect, method=method, **body
        )
        return data

    async def payments(self, bill: dict[str, Any], who: Staff) -> dict[str, Any]:
        data: dict[str, Any] = await self.call("GET", f"/bills/{bill['id']}/payments", who)
        return data

    async def fund(self, customer_id: uuid.UUID, amount: int) -> None:
        """Credit a wallet through the ledger (an approved adjustment)."""
        async with UnitOfWork(self.app.container.session_factory) as uow:
            await Ledger(uow.session, self.app.container.settings).post(
                EntryKind.ADJUSTMENT,
                customer_id,
                amount,
                key=f"fund:{uuid.uuid4()}",
                reference_type="test",
                reference_id=uuid.uuid4(),
                actor_type="SYSTEM",
            )
            await uow.commit()


async def pos(app: DbApp, **overrides: Any) -> Pos:
    k = await kitchen(app, **overrides)
    return Pos(k, await staff(app, "CASHIER", k.outlet))


@asynccontextmanager
async def invoicing_consumer(app: DbApp, **overrides: Any) -> AsyncIterator[InvoicingConsumer]:
    engine = create_async_engine(app.db.app_url)
    settings = make_settings(DATABASE_URL=app.db.app_url, **overrides)
    try:
        yield InvoicingConsumer(settings, NoPublisher(), session_factory=build_session_factory(engine))
    finally:
        await engine.dispose()


async def order_status_events(consumer: InvoicingConsumer) -> list[OutboxEvent]:
    """Every order event (published or not): the invoicing group reads the topic independently of the others."""
    async with consumer.session_factory() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(OutboxEvent.topic == Topic.ORDERS_EVENTS.value).order_by(OutboxEvent.seq)
        )
        return list(rows.all())


async def deliver_to(consumer: InvoicingConsumer, rows: Sequence[OutboxEvent]) -> list[Outcome]:
    outcomes = []
    for row in rows:
        record = InboundRecord(
            topic=row.topic, partition=0, offset=row.seq, key=row.aggregate_id.encode(), value=None, headers=[]
        )
        outcomes.append(await consumer.consume(to_envelope(row, "test"), record))
        async with consumer.session_factory() as session, session.begin():
            await session.execute(
                update(OutboxEvent).where(OutboxEvent.id == row.id).values(published_at=row.created_at)
            )
    return outcomes
