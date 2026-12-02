"""
PURPOSE:    Shared setup for the Phase 8 inventory tests: ingredients and recipes through the API (head office), stock
            in / out through adjustments, an outlet's stock row and batches, the books check (ledger replays to the
            stock row, batches add up to on_hand), and the `inventory-deduct` consumer driven over the outbox.
LAYER:      tests
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.core.db import build_session_factory
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.inventory.consumer import InventoryDeductionConsumer
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows
from tests.integration.coupon_support import ADMIN
from tests.integration.payment_support import NoPublisher

INV = f"{ADMIN}/inventory"


def outlet_inv(outlet: str) -> str:
    return f"{ADMIN}/outlets/{outlet}/inventory"


async def call(app: DbApp, verb: str, url: str, headers: dict[str, str], expect: int = 200, **json: Any) -> Any:
    resp = await app.client.request(verb, url, headers=headers, json=json if verb not in ("GET", "DELETE") else None)
    assert resp.status_code == expect, resp.text
    body = resp.json()
    return body["data"] if expect < 300 else body["errors"][0]


async def item(app: DbApp, root: dict[str, str], code: str, unit: str = "g", rule: str = "FEFO") -> str:
    data = await call(
        app, "POST", f"{INV}/items", root, 201, code=code, name=code.title(), unit=unit, deduction_rule=rule
    )
    return str(data["id"])


async def recipe(app: DbApp, root: dict[str, str], variant: str, *lines: tuple[str, int], expect: int = 200) -> Any:
    return await call(
        app, "PUT", f"{INV}/recipes/{variant}", root, expect, lines=[{"item_id": i, "qty": q} for i, q in lines]
    )


async def adjust(
    app: DbApp,
    headers: dict[str, str],
    outlet: str,
    item_id: str,
    delta: int,
    *,
    expires_on: date | None = None,
    expect: int = 200,
    reason: str = "test adjustment",
) -> Any:
    body: dict[str, Any] = {"delta": delta, "reason": reason}
    if expires_on is not None:
        body["expires_on"] = expires_on.isoformat()
    return await call(app, "POST", f"{outlet_inv(outlet)}/stock/{item_id}/adjustments", headers, expect, **body)


async def stock(app: DbApp, headers: dict[str, str], outlet: str, item_id: str) -> dict[str, Any]:
    data: dict[str, Any] = await call(app, "GET", f"{outlet_inv(outlet)}/stock/{item_id}", headers)
    return data


async def books(app: DbApp, outlet: str, item_id: str) -> dict[str, int]:
    """The stock row vs its ledger vs its batches: they must agree (asserted here, returned for the caller)."""
    oid, iid = uuid.UUID(outlet), uuid.UUID(item_id)
    row = (
        await db_rows(
            app.db, "SELECT on_hand, reserved FROM inventory_stock WHERE outlet_id = $1 AND item_id = $2", oid, iid
        )
    )[0]
    led = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(on_hand_delta), 0) AS oh, coalesce(sum(reserved_delta), 0) AS rs FROM stock_ledger"
            " WHERE outlet_id = $1 AND item_id = $2",
            oid,
            iid,
        )
    )[0]
    last = await db_rows(
        app.db,
        "SELECT on_hand_after, reserved_after FROM stock_ledger WHERE outlet_id = $1 AND item_id = $2"
        " ORDER BY id DESC LIMIT 1",
        oid,
        iid,
    )
    batches = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(qty_remaining), 0) AS s FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2",
            oid,
            iid,
        )
    )[0]["s"]
    held = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(l.qty), 0) AS s FROM stock_hold_lines l JOIN stock_holds h ON h.id = l.hold_id"
            " WHERE h.outlet_id = $1 AND l.item_id = $2 AND h.status = 'HELD'",
            oid,
            iid,
        )
    )[0]["s"]
    assert (led["oh"], led["rs"]) == (row["on_hand"], row["reserved"]), (dict(led), dict(row))  # the ledger replays
    if last:
        assert (last[0]["on_hand_after"], last[0]["reserved_after"]) == (row["on_hand"], row["reserved"])
    assert batches == row["on_hand"], (batches, dict(row))  # the shelves hold what the row says
    assert held == row["reserved"], (held, dict(row))  # every reserved unit belongs to a HELD hold
    return {"on_hand": row["on_hand"], "reserved": row["reserved"]}


@asynccontextmanager
async def deduct_consumer(app: DbApp, **overrides: Any) -> AsyncIterator[InventoryDeductionConsumer]:
    engine = create_async_engine(app.db.app_url)
    settings = make_settings(DATABASE_URL=app.db.app_url, **overrides)
    try:
        yield InventoryDeductionConsumer(settings, NoPublisher(), session_factory=build_session_factory(engine))
    finally:
        await engine.dispose()


async def status_events(consumer: InventoryDeductionConsumer, status: str | None = None) -> list[OutboxEvent]:
    async with consumer.session_factory() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.topic == Topic.ORDERS_EVENTS.value, OutboxEvent.event_type == "OrderStatusChanged")
            .order_by(OutboxEvent.seq)
        )
        return [r for r in rows.all() if status is None or r.payload.get("status") == status]


async def deliver(consumer: InventoryDeductionConsumer, rows: Sequence[OutboxEvent]) -> list[Outcome]:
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


async def stock_low_events(app: DbApp) -> list[dict[str, Any]]:
    rows = await db_rows(
        app.db,
        "SELECT payload FROM outbox_events WHERE topic = $1 AND event_type = 'StockLow' ORDER BY seq",
        Topic.INVENTORY_EVENTS.value,
    )
    return [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"] for r in rows]
