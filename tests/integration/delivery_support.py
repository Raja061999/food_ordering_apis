"""
Helpers for the delivery tests (Phase 9a): a shop with a dispatcher, riders (profile -> KYC -> on duty -> a position
near the outlet), an order driven to PREPARING with its delivery created by the REAL consumer (no broker: the
outbox rows are delivered by hand), one dispatch pass, and the rider / dispatcher calls.
"""

from __future__ import annotations

import itertools
import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select, update

from app.common.static_data.kafka_topics import Topic
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.delivery.consumer import DeliveryCreationConsumer
from app.modules.delivery.dispatch import DispatchPass, run_dispatch_pass
from tests.conftest import DbApp
from tests.integration.checkout_support import ready_shop
from tests.integration.coupon_support import ADMIN, Shop
from tests.integration.kitchen_support import Staff, staff
from tests.integration.order_change_support import Placed, place
from tests.integration.payment_support import NoPublisher

OUTLET_LAT, OUTLET_LNG = 12.9719, 77.6412  # seed_outlet's location
RIDER = f"{ADMIN}/rider"
_phones = itertools.count(10_000)


def near(metres: float, bearing_deg: float = 0.0) -> tuple[float, float]:
    """A point `metres` from the outlet (flat-earth approximation: fine below a few km)."""
    b = math.radians(bearing_deg)
    dlat = metres * math.cos(b) / 111_320.0
    dlng = metres * math.sin(b) / (111_320.0 * math.cos(math.radians(OUTLET_LAT)))
    return OUTLET_LAT + dlat, OUTLET_LNG + dlng


@dataclass
class Rider:
    staff: Staff
    id: str

    @property
    def headers(self) -> dict[str, str]:
        return self.staff.headers


@dataclass
class Fleet:
    app: DbApp
    shop: Shop
    dispatcher: Staff  # DELIVERY_MANAGER at the outlet
    riders: list[Rider] = field(default_factory=list)

    @property
    def outlet(self) -> str:
        return self.shop.outlet

    def url(self, path: str) -> str:
        return f"{ADMIN}/outlets/{self.outlet}{path}"

    async def rider(
        self,
        metres: float = 500,
        *,
        max_active: int = 2,
        verified: bool = True,
        on_duty: bool = True,
        bearing: float = 0.0,
    ) -> Rider:
        person = await staff(self.app, "RIDER", self.outlet)
        resp = await self.app.client.post(
            self.url("/riders"),
            headers=self.dispatcher.headers,
            json={"admin_user_id": str(person.admin_id), "home_outlet_id": self.outlet, "max_active": max_active},
        )
        assert resp.status_code == 201, resp.text
        r = Rider(person, resp.json()["data"]["id"])
        if verified:
            ok = await self.app.client.put(
                self.url(f"/riders/{r.id}/kyc"), headers=self.dispatcher.headers, json={"status": "VERIFIED"}
            )
            assert ok.status_code == 200, ok.text
        if verified and on_duty:
            started = await self.app.client.post(f"{RIDER}/shift/start", headers=r.headers)
            assert started.status_code == 201, started.text
            await self.move(r, metres, bearing)
        self.riders.append(r)
        return r

    async def move(self, r: Rider, metres: float, bearing: float = 0.0, *, at: datetime | None = None) -> Any:
        lat, lng = near(metres, bearing)
        when = (at or datetime.now(UTC)).isoformat()
        resp = await self.app.client.put(
            f"{RIDER}/position", headers=r.headers, json={"lat": lat, "lng": lng, "recorded_at": when}
        )
        return resp

    async def order(self, *, method: str = "COD") -> Placed:
        """A DELIVERY order, accepted and PREPARING, its delivery created by the consumer."""
        p = await place(
            self.app, f"+9198{next(_phones):08d}", (self.shop.biryani_small, 1), shop=self.shop, method=method
        )
        await self.status(p.order_id, "accept")
        await self.status(p.order_id, "PREPARING")
        await consume_order_events(self.app)
        return p

    async def status(self, order_id: str, to: str) -> httpx.Response:
        if to == "accept":
            resp = await self.app.client.post(self.url(f"/orders/{order_id}/accept"), headers=self.shop.root, json={})
        else:
            resp = await self.app.client.post(
                self.url(f"/orders/{order_id}/status"), headers=self.shop.root, json={"to": to}
            )
        assert resp.status_code == 200, resp.text
        return resp

    async def board(self) -> list[dict[str, Any]]:
        resp = await self.app.client.get(self.url("/deliveries"), headers=self.dispatcher.headers)
        assert resp.status_code == 200, resp.text
        data: list[dict[str, Any]] = resp.json()["data"]
        return data

    async def delivery_of(self, order_id: str) -> dict[str, Any]:
        rows = [d for d in await self.board() if d["order_id"] == order_id]
        assert rows, f"no active delivery for {order_id}"
        return rows[0]

    async def dispatch(self) -> DispatchPass:
        return await run_dispatch_pass(self.app.container.session_factory, self.app.container.settings)

    async def offer_of(self, r: Rider) -> dict[str, Any] | None:
        resp = await self.app.client.get(f"{RIDER}/offers", headers=r.headers)
        assert resp.status_code == 200, resp.text
        offers: list[dict[str, Any]] = resp.json()["data"]
        return offers[0] if offers else None

    async def act(self, r: Rider, path: str, **body: Any) -> httpx.Response:
        return await self.app.client.post(f"{RIDER}{path}", headers=r.headers, json=body or None)

    async def accept_next(self, r: Rider) -> dict[str, Any]:
        offer = await self.offer_of(r)
        assert offer is not None, "no offer"
        resp = await self.act(r, f"/offers/{offer['id']}/accept")
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def customer_code(self, p: Placed) -> str | None:
        resp = await self.app.client.get(f"/api/v1/customer/orders/{p.order_id}", headers=p.buyer.headers)
        assert resp.status_code == 200, resp.text
        delivery = resp.json()["data"]["delivery"]
        return None if delivery is None else delivery["code"]


async def fleet(app: DbApp) -> Fleet:
    s = await ready_shop(app)
    return Fleet(app, s, await staff(app, "DELIVERY_MANAGER", s.outlet))


async def consume_order_events(app: DbApp) -> list[Outcome]:
    """Every pending order event through the REAL DeliveryCreationConsumer, in commit order; marked published."""
    consumer = DeliveryCreationConsumer(
        app.container.settings, NoPublisher(), session_factory=app.container.session_factory
    )
    async with app.container.session_factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.topic == Topic.ORDERS_EVENTS.value, OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.seq)
                )
            ).all()
        )
    outcomes = []
    for row in rows:
        record = InboundRecord(
            topic=row.topic, partition=0, offset=row.seq, key=row.aggregate_id.encode(), value=None, headers=[]
        )
        outcomes.append(await consumer.consume(to_envelope(row, "test"), record))
        async with app.container.session_factory() as session, session.begin():
            await session.execute(
                update(OutboxEvent).where(OutboxEvent.id == row.id).values(published_at=row.created_at)
            )
    return outcomes


def uid(value: str) -> uuid.UUID:
    return uuid.UUID(value)
