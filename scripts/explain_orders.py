"""
PURPOSE:    EXPLAIN (ANALYZE, BUFFERS) evidence for the Phase 5b indexes on seeded volume: the statements the REAL
            order / checkout code sends (order history page + cursor page, one order with items and timeline, the
            open-order and prior-order probes, the idempotency lookup, the recovery work list) and the FK actions the
            carts prune triggers (ON DELETE SET NULL on orders / checkout_sagas).
LAYER:      scripts
DEPENDS ON: SQLAlchemy async engine, orders.repository, checkout (idempotency, recovery), scripts.explain_catalog
USED BY:    `uv run python scripts/explain_orders.py > docs/explain/phase5b_orders_checkout.md` after
            `seed_bulk.py --preset catalog | customers | pricing | orders`
RULE: refuses ENV=prod. Read-only.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.common.static_data.checkout import IdempotencyScope
from app.core.config import Environment, Settings
from app.modules.checkout.idempotency import IdempotencyStore
from app.modules.checkout.models import IdempotencyKey
from app.modules.checkout.recovery import stuck_sagas
from app.modules.orders.repository import OrderRepository
from scripts.explain_catalog import capture, explain, summary


async def main() -> None:
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: explain_orders.py refuses to run with ENV=prod")
    dsn = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    engine = create_async_engine(dsn)
    async with engine.connect() as conn:
        busiest = (
            await conn.execute(
                text("SELECT customer_id, count(*) n FROM orders GROUP BY customer_id ORDER BY n DESC LIMIT 1")
            )
        ).one()
        order = (
            await conn.execute(
                text(
                    "SELECT id, placed_at FROM orders WHERE customer_id = :c ORDER BY placed_at DESC LIMIT 1 OFFSET 1"
                ),
                {"c": busiest.customer_id},
            )
        ).one()
        key = (await conn.execute(text("SELECT customer_id, key, request_hash FROM idempotency_keys LIMIT 1"))).first()
        cart = (await conn.execute(text("SELECT id FROM carts LIMIT 1"))).one()
        volume = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM order_items),"
                    " (SELECT count(*) FROM order_status_log), (SELECT count(*) FROM checkout_sagas),"
                    " (SELECT count(*) FROM idempotency_keys), (SELECT count(*) FROM customers)"
                )
            )
        ).one()
        cid = busiest.customer_id
        cases: list[tuple[str, Any]] = [
            (
                "my orders, first page (ix_orders_customer_placed)",
                lambda s: OrderRepository(s).page(cid, limit=21, before=None),
            ),
            (
                "my orders, a cursor page (keyset on (placed_at, id))",
                lambda s: OrderRepository(s).page(cid, limit=21, before=(order.placed_at, order.id)),
            ),
            (
                "one order + items + timeline (PK + owner, pk_order_items, ix_order_status_log_order)",
                lambda s: OrderRepository(s).owned_with_items(cid, order.id),
            ),
            (
                "OrderPort.has_open_orders (ix_orders_customer_open, partial)",
                lambda s: OrderRepository(s).has_open(cid),
            ),
            ("OrderHistory.prior_orders (first-order coupons)", lambda s: OrderRepository(s).count_prior([cid])),
            (
                "recovery work list (ix_checkout_sagas_live, partial)",
                lambda s: s.execute(stuck_sagas(datetime.now(UTC) - timedelta(seconds=30))),
            ),
        ]
        resource = (await conn.execute(text("SELECT resource_id FROM idempotency_keys LIMIT 1"))).first()
        if resource is not None:
            cases.append(
                (
                    "idempotency key by saga: the final answer read (uq_idempotency_keys_resource, 0020)",
                    lambda s: s.execute(
                        select(IdempotencyKey).where(IdempotencyKey.resource_id == resource.resource_id)
                    ),
                )
            )
        if key is not None:
            cases.append(
                (
                    "idempotency lookup (uq_idempotency_keys_customer_scope_key)",
                    lambda s: IdempotencyStore(s).lookup(
                        key.customer_id, IdempotencyScope.CHECKOUT, key.key, key.request_hash
                    ),
                )
            )
        print("# Phase 5b-1: orders + checkout, EXPLAIN (ANALYZE, BUFFERS) on seeded volume\n")
        print(
            f"Volume: {volume[0]:,} orders, {volume[1]:,} order lines, {volume[2]:,} status-log rows, "
            f"{volume[3]:,} checkout sagas, {volume[4]:,} idempotency keys, {volume[5]:,} customers. "
            f"Customer: the busiest ({busiest.n} orders).\n"
        )
        for title, run in cases:

            async def call(session: AsyncSession, run: Any = run) -> Any:
                return await run(session)

            for statement, params in await capture(conn, call):
                plan = await explain(conn, statement, params)
                print(f"## {title}\n\n{summary(plan)}\n\n```\n{plan}\n```\n")
        # The FK actions of `retention.carts` (ON DELETE SET NULL): Postgres runs these lookups per pruned cart.
        for table, index in (("orders", "uq_orders_cart"), ("checkout_sagas", "ix_checkout_sagas_cart")):
            stmt = f"SELECT 1 FROM {table} WHERE cart_id = $1"  # noqa: S608 - fixed names
            plan = await explain(conn, stmt, (cart.id,))
            print(f"## FK action of the carts prune on {table} ({index})\n\n{summary(plan)}\n\n```\n{plan}\n```\n")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
