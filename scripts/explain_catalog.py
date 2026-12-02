"""
PURPOSE:    EXPLAIN (ANALYZE, BUFFERS) evidence for the Phase 3a catalog indexes, before vs after, on seeded volume.
LAYER:      scripts
DEPENDS ON: SQLAlchemy async engine (owner role), modules.catalog.read_repository, modules.outlets.repository
USED BY:    `uv run python scripts/explain_catalog.py` after `scripts/seed_bulk.py --preset catalog`
            Output (markdown) is pasted into docs/INDEXES.md.

HOW: the REAL repository methods run with a cursor hook that captures their SQL + parameters, so the plans are
     of exactly what the API sends. "Before" = the same SQL after `DROP INDEX` inside a transaction that is ROLLED
     BACK (nothing changes). Each query runs once to warm the cache before the measured EXPLAIN.
RULE: refuses ENV=prod (it drops indexes, even if only inside a rolled-back transaction).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from app.common.static_data.catalog import ProductSort
from app.core.config import Environment, Settings
from app.modules.catalog.read_repository import ProductQuery, ProductReadRepository
from app.modules.outlets.repository import OutletRepository

Captured = list[tuple[str, Any]]


async def capture(conn: AsyncConnection, run: Callable[[AsyncSession], Awaitable[Any]]) -> Captured:
    """Run repository code on `conn` and return every (statement, params) it executed."""
    seen: Captured = []

    def hook(_c: Any, _cur: Any, statement: str, params: Any, _ctx: Any, _many: bool) -> None:
        seen.append((statement, params))

    sync = conn.sync_connection
    if sync is None:
        raise RuntimeError("connection is not open")
    event.listen(sync, "before_cursor_execute", hook)
    try:
        await run(AsyncSession(bind=conn))
    finally:
        event.remove(sync, "before_cursor_execute", hook)
    return seen


async def explain(conn: AsyncConnection, statement: str, params: Any) -> str:
    await conn.exec_driver_sql(statement, params)  # warm-up
    rows = await conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + statement, params)
    return "\n".join(r[0] for r in rows)


def summary(plan: str) -> str:
    """Execution time + the scan nodes that actually ran (what the index changes)."""
    exec_ms = re.search(r"Execution Time: ([\d.]+) ms", plan)
    executed = "\n".join(line for line in plan.splitlines() if "never executed" not in line)
    scans = sorted(
        {
            m.group(0)
            for m in re.finditer(
                r"(Index Only Scan|Index Scan|Bitmap Index Scan|Seq Scan)"
                r"(?: Backward)?(?: using \w+)? on \w+",
                executed,
            )
        }
    )
    return f"{exec_ms.group(1) if exec_ms else '?'} ms; " + "; ".join(scans)


async def case(
    engine: Any,
    title: str,
    query_sql: str,
    run: Callable[[AsyncSession], Awaitable[Any]],
    pick: int,
    index: str,
    setup: str | None = None,
) -> str:
    """One before/after section. `pick` = which captured statement to explain."""
    out = [f"### {title}\n", f"Index: `{index}`\n"]
    async with engine.connect() as conn:
        tx = await conn.begin()
        if setup:
            await conn.exec_driver_sql(setup)
            await conn.exec_driver_sql("ANALYZE delivery_zones")
        statements = await capture(conn, run)
        statement, params = statements[pick]
        out.append(f"Query ({len(statements)} statements for this API call; explaining #{pick + 1}): {query_sql}\n")
        after = await explain(conn, statement, params)
        await conn.exec_driver_sql(f"DROP INDEX {index}")
        before = await explain(conn, statement, params)
        await tx.rollback()  # SAFETY: the index (and any setup rows) come back untouched
    out += [
        f"- **Before** (no `{index}`): {summary(before)}",
        f"- **After**: {summary(after)}\n",
        "<details><summary>Plans</summary>\n",
        "Before:\n```",
        before,
        "```\nAfter:\n```",
        after,
        "```\n</details>\n",
    ]
    return "\n".join(out)


async def main(database_url: str) -> None:
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        outlet = (await conn.execute(text("SELECT id FROM outlets WHERE code = 'SEED-001'"))).scalar_one()
        counts = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM products), (SELECT count(*) FROM product_variants), "
                    "(SELECT count(*) FROM outlet_variant_overrides), (SELECT count(*) FROM outlets)"
                )
            )
        ).one()
        lat_lng = (
            await conn.execute(
                text("SELECT ST_Y(location::geometry), ST_X(location::geometry) FROM outlets WHERE id = :o"),
                {"o": outlet},
            )
        ).one()
    oid = uuid.UUID(str(outlet))
    sections = [
        f"Dataset: {counts[0]:,} products, {counts[1]:,} variants, {counts[2]:,} overrides, "
        f"{counts[3]} outlets (scripts/seed_bulk.py --preset catalog, seed 42).\n"
    ]

    def listing(**kw: Any) -> Callable[[AsyncSession], Awaitable[Any]]:
        return lambda s: ProductReadRepository(s).list_products(oid, ProductQuery(limit=20, **kw))

    sections.append(
        await case(
            engine,
            "Customer product list, first page, sorted by name",
            "`GET /outlets/{id}/products?limit=20`",
            listing(sort=ProductSort.NAME),
            1,
            "ix_products_visible_name",
        )
    )
    sections.append(
        await case(
            engine,
            "Trigram search `q=biryani` (ILIKE substring OR similarity)",
            "`GET /outlets/{id}/products?q=biryani`",
            listing(q="biryani", sort=ProductSort.RELEVANCE),
            1,
            "ix_products_name_trgm",
        )
    )
    sections.append(
        await case(
            engine,
            "Variants of the page (batch, effective price per outlet)",
            "3rd statement of the list call",
            listing(sort=ProductSort.NAME),
            2,
            "ix_product_variants_product_id",
        )
    )
    zones_setup = (
        "INSERT INTO delivery_zones (id, outlet_id, name, area, fee_paise, min_order_paise, eta_minutes) "
        "SELECT gen_random_uuid(), (SELECT id FROM outlets WHERE code = 'SEED-002'), 'synthetic ' || g, "
        "ST_MakeEnvelope(x, y, x + 0.02, y + 0.02, 4326)::geography, 0, 0, 30 "
        "FROM generate_series(1, 5000) g, LATERAL (SELECT 68 + (g % 100) * 0.3 AS x, 8 + (g / 100) * 0.4 AS y) c"
    )
    sections.append(
        await case(
            engine,
            "Serviceability: zones covering a point (5,000 extra synthetic zones added inside the transaction)",
            "`GET /serviceability?lat=..&lng=..`",
            lambda s: OutletRepository(s).serviceable(lat=float(lat_lng[0]), lng=float(lat_lng[1])),
            0,
            "ix_delivery_zones_area_active",
            setup=zones_setup,
        )
    )
    await engine.dispose()
    print("\n".join(sections))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=None, help="database name on the MIGRATION_DATABASE_URL server")
    args = parser.parse_args()
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: explain_catalog.py refuses to run with ENV=prod")
    url = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    if args.database:
        url = url.rsplit("/", 1)[0] + "/" + args.database
    asyncio.run(main(url))
