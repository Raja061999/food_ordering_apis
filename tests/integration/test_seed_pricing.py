"""
The pricing seeder (scripts/seed_pricing.py) produces data the ops verifiers accept (6a Part 0): its coupons' counters
match their seeded redemptions, so `verify_coupon_counters` reports no drift (it reported 500 drifting SEEDP coupons
on food_verify before the fix).
"""

from __future__ import annotations

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.coupons.repository import CouponRepository
from scripts.seed_pricing import delete_seeded, seed_pricing
from tests.conftest import DbApp
from tests.integration.checkout_support import buyer, ready_shop

pytestmark = pytest.mark.db


async def test_seeded_coupons_have_counters_matching_their_redemptions(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    for phone in ("+919876543201", "+919876543202", "+919876543203"):
        await buyer(db_app, s, phone, (s.cola, 1))  # customers with ACTIVE carts (the seeder needs them)
    conn = await asyncpg.connect(db_app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        counts = await seed_pricing(conn, coupons=20, redemptions=500)
        assert counts["coupons"] >= 20 and counts["coupon_redemptions"] >= 500
        used = await conn.fetchval("SELECT sum(reserved_count + redeemed_count) FROM coupons WHERE code LIKE 'SEEDP%'")
        assert used == 400  # 7 / 10 REDEEMED + 1 / 10 RESERVED of 500
    finally:
        await conn.close()
    engine = create_async_engine(db_app.db.admin_url)
    try:
        async with async_sessionmaker(engine)() as session:
            assert list(await CouponRepository(session).counter_drift()) == []
    finally:
        await engine.dispose()
    conn = await asyncpg.connect(db_app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await delete_seeded(conn)
        assert await conn.fetchval("SELECT count(*) FROM coupons WHERE code LIKE 'SEEDP%'") == 0
    finally:
        await conn.close()
