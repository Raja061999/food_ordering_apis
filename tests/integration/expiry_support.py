"""
PURPOSE:    Shared setup for the Phase 8c-2 tests: run the expiry watch / the low-stock digest against the test
            database (their own engine, like the scheduler's), read the alerts they wrote to the outbox, an outlet's
            local date from the DB, and batches made through the API with a chosen use-by date.
LAYER:      tests
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.db import build_session_factory
from app.modules.inventory.expiry_watch import ExpiryRun, run_expiry_watch
from app.modules.purchasing.digest import DigestRun, run_low_stock_digest
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.inventory_support import adjust


@asynccontextmanager
async def job_factory(app: DbApp, **overrides: Any) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Settings]]:
    engine = create_async_engine(app.db.app_url)
    try:
        yield build_session_factory(engine), make_settings(DATABASE_URL=app.db.app_url, **overrides)
    finally:
        await engine.dispose()


async def watch(app: DbApp, **overrides: Any) -> ExpiryRun:
    async with job_factory(app, **overrides) as (factory, settings):
        return await run_expiry_watch(factory, settings)


async def digest(app: DbApp, **overrides: Any) -> DigestRun:
    async with job_factory(app, **overrides) as (factory, settings):
        return await run_low_stock_digest(factory, settings)


def _payload(raw: Any) -> dict[str, Any]:
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


async def events(app: DbApp, event_type: str) -> list[dict[str, Any]]:
    rows = await db_rows(
        app.db,
        "SELECT payload, aggregate_id FROM outbox_events WHERE topic = $1 AND event_type = $2 ORDER BY seq",
        Topic.INVENTORY_EVENTS.value,
        event_type,
    )
    return [{**_payload(r["payload"]), "_key": r["aggregate_id"]} for r in rows]


async def alerts(app: DbApp) -> list[tuple[str, str]]:
    """(batch_id, stage) for every batch in every BatchesExpiring event, in order."""
    return [(e["batch_id"], ev["stage"]) for ev in await events(app, "BatchesExpiring") for e in ev["entries"]]


async def local_today(app: DbApp, outlet: str) -> date:
    today: date = await db_val(app.db, "SELECT outlet_local_date($1)", uuid.UUID(outlet))
    return today


async def stage_of(app: DbApp, batch_id: str) -> str:
    stage: str = await db_val(
        app.db, "SELECT expiry_alert_stage FROM inventory_batches WHERE id = $1", uuid.UUID(batch_id)
    )
    return stage


async def batch(app: DbApp, root: dict[str, str], outlet: str, item_id: str, qty: int, expires_on: date | None) -> str:
    """A new batch through a positive adjustment -> its id (the newest batch of the item at the outlet)."""
    await adjust(app, root, outlet, item_id, qty, expires_on=expires_on)
    bid = await db_val(
        app.db,
        "SELECT id FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2 ORDER BY id DESC LIMIT 1",
        uuid.UUID(outlet),
        uuid.UUID(item_id),
    )
    return str(bid)


async def set_timezone(app: DbApp, outlet: str, tz: str) -> None:
    await db_val(app.db, "UPDATE outlets SET timezone = $2 WHERE id = $1", uuid.UUID(outlet), tz)
