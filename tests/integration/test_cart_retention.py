"""Cart retention (`retention.carts`): ACTIVE carts that expired + grace, MERGED / CHECKED_OUT carts untouched for the
grace, are pruned (lines cascade); live carts stay; the batch walks the heap by TID range (no index on expires_at)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.ids import uuid7
from app.retention.policies import policy_named
from app.retention.pruner import prune
from app.scheduler.jobs import JobContext, timed_session_factory
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows
from tests.integration.coupon_support import insert_customers, shop, sql

pytestmark = pytest.mark.db


async def test_expired_and_merged_carts_are_pruned_live_ones_stay(db_app: DbApp) -> None:
    s = await shop(db_app)
    a, b = await insert_customers(db_app.db, 2)
    rows = {
        "expired-active": (a, None, "ACTIVE", "now() - interval '3 days'", "now() - interval '40 days'"),
        "live-active": (b, None, "ACTIVE", "now() + interval '20 days'", "now() - interval '10 days'"),
        "old-merged": (None, "h1" * 32, "MERGED", "now() - interval '3 days'", "now() - interval '5 days'"),
        "fresh-merged": (None, "h2" * 32, "MERGED", "now() + interval '6 days'", "now()"),
        "expired-guest": (None, "h3" * 32, "ACTIVE", "now() - interval '2 days'", "now() - interval '9 days'"),
    }
    ids = {}
    for name, (customer_id, token_hash, status, expires, updated) in rows.items():
        ids[name] = uuid7()
        await sql(
            db_app.db,
            f"INSERT INTO carts (id, customer_id, guest_token_hash, status, expires_at, updated_at, version)"  # noqa: S608
            f" VALUES ($1, $2, $3, $4, {expires}, {updated}, 1)",
            ids[name],
            customer_id,
            token_hash,
            status,
        )
        await sql(
            db_app.db, "INSERT INTO cart_items (cart_id, variant_id, qty) VALUES ($1, $2::uuid, 1)", ids[name], s.cola
        )
    await sql(
        db_app.db, "UPDATE carts SET merged_into_cart_id = $1 WHERE id = $2", ids["expired-active"], ids["fresh-merged"]
    )

    engine = create_async_engine(db_app.db.app_url)
    try:
        ctx = JobContext(
            settings=make_settings(DATABASE_URL=db_app.db.app_url),
            session_factory=timed_session_factory(engine, statement_timeout_ms=5000, lock_timeout_ms=1000),
        )
        result = await prune(policy_named("carts"), ctx)
    finally:
        await engine.dispose()
    assert result["complete"] and result["deleted"] == {"carts": 3}
    left = {r["id"]: r for r in await db_rows(db_app.db, "SELECT id, merged_into_cart_id FROM carts")}
    assert set(left) == {ids["live-active"], ids["fresh-merged"]}
    assert left[ids["fresh-merged"]]["merged_into_cart_id"] is None  # FK SET NULL: its target was pruned
    assert len(await db_rows(db_app.db, "SELECT 1 FROM cart_items")) == 2  # lines cascaded


async def test_identity_tombstones_are_kept_24_months_then_pruned(db_app: DbApp) -> None:
    for months_ago, kind in ((25, "PHONE"), (23, "EMAIL")):
        created = f"now() - interval '{months_ago} months'"
        await sql(
            db_app.db,
            f"INSERT INTO customer_identity_tombstones (id, kind, key_id, identifier_hash, customer_id, created_at)"  # noqa: S608
            f" VALUES ((lpad(to_hex((extract(epoch FROM {created}) * 1000)::bigint), 12, '0') || '7000'"
            f" || '8000' || substr(md5($1), 1, 12))::uuid, $1, 'k1', md5($1) || md5($1), gen_random_uuid(), {created})",
            kind,
        )
    engine = create_async_engine(db_app.db.app_url)
    try:
        ctx = JobContext(
            settings=make_settings(DATABASE_URL=db_app.db.app_url),
            session_factory=timed_session_factory(engine, statement_timeout_ms=5000, lock_timeout_ms=1000),
        )
        result = await prune(policy_named("customer_identity_tombstones"), ctx)
    finally:
        await engine.dispose()
    assert result["deleted"] == {"customer_identity_tombstones": 1}
    assert [r["kind"] for r in await db_rows(db_app.db, "SELECT kind FROM customer_identity_tombstones")] == ["EMAIL"]
