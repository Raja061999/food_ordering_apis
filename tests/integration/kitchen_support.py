"""
PURPOSE:    Shared setup for the 7a outlet-order / kitchen tests: a ready shop with staff (outlet manager, kitchen
            manager, cashier, chefs with profiles), the outlet order calls, and delivery of foodapp.orders.events.v1
            outbox rows to the REAL KotGenerationConsumer without a broker (the envelope the publisher builds).
LAYER:      tests
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.core.db import build_session_factory
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.kitchen.consumer import KotGenerationConsumer
from tests.conftest import ADMIN_ORIGIN, DbApp, make_settings
from tests.integration.auth_helpers import PASSWORD, login_admin, seed_admin
from tests.integration.cart_support import db_rows
from tests.integration.checkout_support import ready_shop
from tests.integration.coupon_support import ADMIN, Shop
from tests.integration.order_change_support import Placed, place
from tests.integration.payment_support import NoPublisher

_emails = itertools.count(1)


@dataclass
class Staff:
    headers: dict[str, str]
    admin_id: uuid.UUID
    chef_id: str | None = None


@dataclass
class Kitchen:
    app: DbApp
    shop: Shop
    manager: Staff  # OUTLET_MANAGER of the outlet
    kitchen_manager: Staff  # KITCHEN_MANAGER of the outlet
    cashier: Staff
    chefs: list[Staff] = field(default_factory=list)
    overrides: dict[str, Any] = field(default_factory=dict)  # the app's settings overrides, for the consumer too

    @property
    def outlet(self) -> str:
        return self.shop.outlet

    def orders(self, path: str = "", outlet: str | None = None) -> str:
        return f"{ADMIN}/outlets/{outlet or self.outlet}/orders{path}"

    def kitchen(self, path: str = "", outlet: str | None = None) -> str:
        return f"{ADMIN}/outlets/{outlet or self.outlet}/kitchen{path}"

    async def place(self, *lines: tuple[str, int], phone: str | None = None, **kw: Any) -> Placed:
        return await place(self.app, phone or f"+9198765{next(_emails):05d}", *lines, shop=self.shop, **kw)

    async def accept(self, order_id: str, *, who: Staff | None = None, expect: int = 200) -> httpx.Response:
        resp = await self.app.client.post(
            self.orders(f"/{order_id}/accept"), headers=(who or self.manager).headers, json={}
        )
        assert resp.status_code == expect, resp.text
        return resp

    async def kots(self, *, who: Staff | None = None, **params: Any) -> list[dict[str, Any]]:
        resp = await self.app.client.get(self.kitchen("/kots"), headers=(who or self.manager).headers, params=params)
        assert resp.status_code == 200, resp.text
        data: list[dict[str, Any]] = resp.json()["data"]
        return data

    async def act(self, kot_id: str, action: str, who: Staff, expect: int = 200, **body: Any) -> dict[str, Any]:
        resp = await self.app.client.post(self.kitchen(f"/kots/{kot_id}/{action}"), headers=who.headers, json=body)
        assert resp.status_code == expect, resp.text
        out: dict[str, Any] = resp.json()["data"] if expect < 300 else resp.json()["errors"][0]
        return out

    async def status_of(self, order_id: str) -> str:
        rows = await db_rows(self.app.db, "SELECT status FROM orders WHERE id = $1", uuid.UUID(order_id))
        return str(rows[0]["status"])


async def staff(app: DbApp, role: str, outlet: str | None) -> Staff:
    email = f"staff{next(_emails)}@example.com"
    admin_id = await seed_admin(app.db, email, roles=[(role, uuid.UUID(outlet)) if outlet else role])
    tokens = await login_admin(app.client, email, PASSWORD)
    return Staff({"Authorization": f"Bearer {tokens['access_token']}", "Origin": ADMIN_ORIGIN}, admin_id)


async def add_chef(
    k: Kitchen, *, skills: Sequence[str] = (), on_shift: bool = True, outlet: str | None = None
) -> Staff:
    chef = await staff(k.app, "CHEF", outlet or k.outlet)
    resp = await k.app.client.post(
        k.kitchen("/chefs", outlet),
        headers=(k.kitchen_manager if outlet is None else Staff(k.shop.root, uuid.uuid4())).headers,
        json={"admin_user_id": str(chef.admin_id), "skills": list(skills), "on_shift": on_shift},
    )
    assert resp.status_code == 201, resp.text
    chef.chef_id = resp.json()["data"]["id"]
    k.chefs.append(chef)
    return chef


async def kitchen(app: DbApp, *, chefs: Sequence[Sequence[str]] = ((),), **overrides: Any) -> Kitchen:
    """A priced shop with staff; one chef per entry of `chefs` (its skills), all on shift. `overrides`: the
    settings the app was made with (the KOT consumer gets them too)."""
    shop = await ready_shop(app)
    k = Kitchen(
        app,
        shop,
        manager=await staff(app, "OUTLET_MANAGER", shop.outlet),
        kitchen_manager=await staff(app, "KITCHEN_MANAGER", shop.outlet),
        cashier=await staff(app, "CASHIER", shop.outlet),
        overrides=overrides,
    )
    for skills in chefs:
        await add_chef(k, skills=skills)
    return k


async def add_station(k: Kitchen, code: str, name: str | None = None) -> dict[str, Any]:
    resp = await k.app.client.post(
        k.kitchen("/stations"), headers=k.kitchen_manager.headers, json={"code": code, "name": name or code.title()}
    )
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def route_category(k: Kitchen, category_id: str, code: str | None) -> None:
    resp = await k.app.client.put(
        f"{ADMIN}/kitchen/routing/categories/{category_id}", headers=k.shop.root, json={"station_code": code}
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------- the KOT consumer without a broker
@asynccontextmanager
async def kot_consumer(app: DbApp, **overrides: Any) -> AsyncIterator[KotGenerationConsumer]:
    engine = create_async_engine(app.db.app_url)
    settings = make_settings(DATABASE_URL=app.db.app_url, **overrides)
    try:
        yield KotGenerationConsumer(settings, NoPublisher(), session_factory=build_session_factory(engine))
    finally:
        await engine.dispose()


async def order_events(consumer: KotGenerationConsumer, event_type: str | None = None) -> list[OutboxEvent]:
    async with consumer.session_factory() as session:
        stmt = select(OutboxEvent).where(
            OutboxEvent.topic == Topic.ORDERS_EVENTS.value, OutboxEvent.published_at.is_(None)
        )
        if event_type:
            stmt = stmt.where(OutboxEvent.event_type == event_type)
        return list((await session.scalars(stmt.order_by(OutboxEvent.seq))).all())


async def deliver(consumer: KotGenerationConsumer, rows: Sequence[OutboxEvent] | None = None) -> list[Outcome]:
    """Deliver rows (default: every pending order event, in commit order) and mark them published."""
    rows = list(rows) if rows is not None else await order_events(consumer)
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


async def accepted_with_kots(k: Kitchen, *lines: tuple[str, int], **kw: Any) -> tuple[Placed, list[dict[str, Any]]]:
    """Place -> accept -> consume OrderConfirmed: the order (CONFIRMED) and its tickets."""
    placed = await k.place(*lines, **kw)
    await k.accept(placed.order_id)
    async with kot_consumer(k.app, **k.overrides) as consumer:
        await deliver(consumer, await order_events(consumer, "OrderConfirmed"))
    tickets = [t for t in await k.kots() if t["order_id"] == placed.order_id]
    return placed, tickets
