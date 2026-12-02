"""
PURPOSE:    EXPLAIN (ANALYZE, BUFFERS) evidence for the priced cart (Phase 5a-2) on seeded volume: the 4 statements
            CartPricingLoader sends for the BIGGEST seeded customer cart that has a coupon and a default address.
LAYER:      scripts
DEPENDS ON: SQLAlchemy async engine, modules.cart.pricing_loader, scripts.explain_catalog (capture / explain)
USED BY:    `uv run python scripts/explain_cart_pricing.py > docs/explain/phase5a2_cart_pricing.md` after
            `seed_bulk.py --preset catalog`, `--preset customers`, `--preset pricing`

HOW: the REAL loader runs with a cursor hook that captures its SQL + parameters (plans of exactly what the API
     sends); each statement runs once to warm the cache, then EXPLAIN ANALYZE. Read-only. No new index in 5a-2.
RULE: refuses ENV=prod.
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import Environment, Settings
from app.modules.cart.pricing_loader import CartPricingLoader
from scripts.explain_catalog import capture, explain, summary

TITLES = (
    "(1) cart + ordered items + coupon row + DB clock",
    "(2) prices / availability / tax class / combo components / category ancestry of ALL lines",
    "(3) outlet + windows + holidays + default address + covering zone (ST_Covers)",
    "(4) coupon scopes + allowlist + per-user uses across linked identities",
)


async def main() -> None:
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: explain_cart_pricing.py refuses to run with ENV=prod")
    dsn = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    engine = create_async_engine(dsn)
    async with engine.connect() as conn:
        pick = (
            await conn.execute(
                text(
                    "SELECT k.customer_id, count(i.*) AS n FROM carts k JOIN cart_items i ON i.cart_id = k.id"
                    " JOIN customer_addresses a ON a.customer_id = k.customer_id AND a.is_default"
                    " AND a.deleted_at IS NULL"
                    " WHERE k.status = 'ACTIVE' AND k.applied_coupon_id IS NOT NULL"
                    " GROUP BY k.customer_id ORDER BY n DESC, k.customer_id LIMIT 1"
                )
            )
        ).one()
        volume = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM customers), (SELECT count(*) FROM customer_addresses),"
                    " (SELECT count(*) FROM carts), (SELECT count(*) FROM cart_items),"
                    " (SELECT count(*) FROM product_variants), (SELECT count(*) FROM categories),"
                    " (SELECT count(*) FROM outlet_variant_overrides), (SELECT count(*) FROM coupons),"
                    " (SELECT count(*) FROM coupon_redemptions), (SELECT count(*) FROM outlet_holidays)"
                )
            )
        ).one()

        async def run(session: AsyncSession) -> Any:
            loader = CartPricingLoader(session, settings)
            loaded = await loader.load_cart(customer_id=pick.customer_id, guest_hash=None)
            assert loaded is not None  # noqa: S101
            return await loader.load(loaded, customer_id=pick.customer_id, address_id=None, rounding="half_up")

        seen = await capture(conn, run)
        print("# Phase 5a-2: priced cart, EXPLAIN (ANALYZE, BUFFERS) on seeded volume\n")
        print(
            f"Volume: {volume[0]:,} customers, {volume[1]:,} addresses, {volume[2]:,} carts, {volume[3]:,} cart lines,"
            f" {volume[4]:,} variants, {volume[5]:,} categories, {volume[6]:,} overrides, {volume[7]:,} coupons,"
            f" {volume[8]:,} redemptions, {volume[9]:,} holidays.\n"
        )
        print(f"Cart: the biggest seeded cart with a coupon and a default address ({pick.n} lines).")
        print(f"Statements sent by `CartPricingLoader`: **{len(seen)}**.\n")
        for title, (statement, params) in zip(TITLES, seen, strict=True):
            plan = await explain(conn, statement, params)
            print(f"## {title}\n\n{summary(plan)}\n\n```\n{plan}\n```\n")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
