"""
PURPOSE:    EXPLAIN (ANALYZE, BUFFERS) evidence for the Phase 7a indexes on seeded volume: the outlet order queue, the
            auto-reject scan, the kitchen queue, the chef claim (SKIP LOCKED), the next KOT number, least-load chef
            counts and station routing. The statements have the shape the code sends (kitchen.service, tickets,
            numbering, assignment, orders.outlet), with sample ids picked from the data.
LAYER:      scripts
DEPENDS ON: SQLAlchemy async engine, scripts.explain_catalog (explain, summary)
USED BY:    `uv run python scripts/explain_kitchen.py > docs/explain/phase7a_kitchen.md` on a database with orders and
            KOTs (the 7a live run seeds kots in food_verify)
RULE: refuses ENV=prod. Read-only (everything runs in a transaction that is rolled back).
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Environment, Settings
from scripts.explain_catalog import explain, summary


async def main() -> None:
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: explain_kitchen.py refuses to run with ENV=prod")
    dsn = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    engine = create_async_engine(dsn)
    async with engine.connect() as conn:
        outlet = (
            await conn.execute(text("SELECT outlet_id FROM kots GROUP BY outlet_id ORDER BY count(*) DESC LIMIT 1"))
        ).scalar_one()
        order = (
            await conn.execute(text("SELECT order_id FROM kots WHERE outlet_id = :o LIMIT 1"), {"o": outlet})
        ).scalar_one()
        volume = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM kots),"
                    " (SELECT count(*) FROM kots WHERE status IN ('IN_PROGRESS', 'QUEUED')),"
                    " (SELECT count(*) FROM chef_profiles)"
                )
            )
        ).one()
        print("# EXPLAIN: Phase 7a (outlet order flow + kitchen, migrations 0027 / 0028)\n")
        print(
            f"orders: {volume[0]}, kots: {volume[1]} (open: {volume[2]}), chef profiles: {volume[3]}. "
            "Each block: the statement, then the plan. Read-only (rolled back).\n"
        )
        cases = [
            (
                "outlet queue: open orders of an outlet, oldest first (orders.outlet.queue)",
                "SELECT id FROM orders WHERE outlet_id = $1 AND status IN ('PENDING', 'CONFIRMED')"
                " ORDER BY placed_at, id LIMIT 100",
                (outlet,),
            ),
            (
                "auto-reject: PENDING past the cutoff (orders.outlet.auto_reject_stale)",
                "SELECT id FROM orders WHERE status = 'PENDING' AND pending_at < now() - interval '600 seconds'"
                " ORDER BY pending_at LIMIT 100",
                (),
            ),
            (
                "kitchen queue: open tickets, priority then age (kitchen.service.queue)",
                "SELECT id FROM kots WHERE outlet_id = $1 AND status IN ('IN_PROGRESS', 'QUEUED')"
                " ORDER BY priority DESC, created_at, id LIMIT 200",
                (outlet,),
            ),
            (
                "chef claim: next QUEUED unassigned ticket, SKIP LOCKED (kitchen.service.claim)",
                "SELECT id FROM kots WHERE outlet_id = $1 AND status = 'QUEUED' AND chef_id IS NULL"
                " ORDER BY priority DESC, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED",
                (outlet,),
            ),
            (
                "next KOT number: max(kot_no) of (outlet, today) (kitchen.numbering.next_kot_no)",
                "SELECT coalesce(max(kot_no), 0) FROM kots WHERE outlet_id = $1"
                " AND business_date = (SELECT max(business_date) FROM kots WHERE outlet_id = $1)",
                (outlet,),
            ),
            (
                "least load: on-shift chefs by open tickets (kitchen.assignment)",
                "SELECT c.id FROM chef_profiles c LEFT JOIN kots k"
                " ON k.chef_id = c.id AND k.status IN ('IN_PROGRESS', 'QUEUED')"
                " WHERE c.outlet_id = $1 AND c.on_shift AND c.is_active"
                " GROUP BY c.id ORDER BY count(k.id), c.id LIMIT 1",
                (outlet,),
            ),
            (
                "an order's tickets (KOT creation: existing stations; void on cancel)",
                "SELECT station_code FROM kots WHERE order_id = $1",
                (order,),
            ),
        ]
        try:  # the connection's (auto-begun) transaction: rolled back, so the claim's row lock is never kept
            for title, statement, params in cases:
                plan = await explain(conn, statement, params)
                print(f"### {title}\n```\n{statement}\n{plan}\n```\n{summary(plan)}\n")
        finally:
            await conn.rollback()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
