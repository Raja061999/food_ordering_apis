"""
PURPOSE:    Bulk dataset generator for EXPLAIN evidence and load tests (SPEC Part 6.1): Faker rows streamed into
            Postgres with COPY (asyncpg `copy_records_to_table`), in dependency order, at a configurable scale.
LAYER:      scripts
DEPENDS ON: Faker, asyncpg, core.config, common.ids
USED BY:    `uv run python scripts/seed_bulk.py --scale 0.01 [--only customers,orders] [--dry-run]`
            `uv run python scripts/seed_bulk.py --preset catalog [--products 5000 --outlets 20] [--replace]`
            `uv run python scripts/seed_bulk.py --preset customers [--customers 100000] [--replace]` (5a-1: addresses,
            customer + guest carts; needs the catalog preset first)
            `uv run python scripts/seed_bulk.py --preset pricing [--coupons 500 --redemptions 200000] [--replace]`
            (5a-2: outlet windows + holidays, scoped coupons, redemptions, coupons on carts; needs customers first)
            `uv run python scripts/seed_bulk.py --preset orders [--orders 300000] [--replace]`
            (5b: placed orders + lines + status log + sagas + idempotency keys; needs customers first)

STATUS (Phase 3a): `--preset catalog` is real (scripts/seed_catalog.py: outlets + zones, category tree,
products, variants, overrides). The generic per-table plan below is still a skeleton.
RULE: refuses ENV=prod.

STATUS (Phase 1b): skeleton. The plan, CLI, COPY plumbing and row-iterator contract are real; each table's row
generator raises NotImplementedError until its table exists (the phase is noted per table).

PERF: COPY is ~10-50x faster than batched INSERTs. Rows are produced by generators in CHUNK_SIZE batches
(Iterator pattern), so memory stays flat even for 20M rows. Index creation and FK checks dominate at this
size: the real implementation will load into tables before their secondary indexes exist, then build the
indexes CONCURRENTLY and ANALYZE.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import asyncpg
from faker import Faker

from app.core.config import Environment, Settings
from scripts import seed_customers, seed_orders, seed_pricing
from scripts.seed_catalog import CatalogSize, delete_seeded, seed_catalog

CHUNK_SIZE = 10_000
Row = tuple[Any, ...]
RowFactory = Callable[[Faker, int], Iterator[Row]]


@dataclass(frozen=True, slots=True)
class TablePlan:
    """One table to fill: target row count at scale 1.0, columns, generator and the phase that creates the table."""

    table: str
    rows_at_full_scale: int
    columns: tuple[str, ...]
    phase: int
    factory: RowFactory | None = None


def _not_yet(table: str, phase: int) -> RowFactory:
    def factory(_: Faker, __: int) -> Iterator[Row]:
        raise NotImplementedError(f"{table}: table is created in Phase {phase}; generator lands with it")

    return factory


# RULE: dependency order (parents before children) so FKs are satisfiable during load.
PLAN: tuple[TablePlan, ...] = (
    TablePlan("outlets", 50, ("id", "name", "city", "state_code"), phase=3),
    TablePlan("customers", 200_000, ("id", "phone", "email", "name", "created_at"), phase=2),
    TablePlan("customer_addresses", 300_000, ("id", "customer_id", "line1", "city", "location"), phase=5),
    TablePlan("categories", 400, ("id", "outlet_id", "parent_id", "name"), phase=3),
    TablePlan("products", 20_000, ("id", "outlet_id", "category_id", "name", "tags"), phase=3),
    TablePlan("product_variants", 50_000, ("id", "product_id", "label", "price_paise"), phase=3),
    TablePlan("orders", 1_000_000, ("id", "outlet_id", "customer_id", "status", "total_paise", "created_at"), phase=5),
    TablePlan("order_items", 5_000_000, ("id", "order_id", "variant_id", "qty", "unit_price_paise"), phase=5),
    TablePlan("wallet_ledger", 10_000_000, ("id", "wallet_id", "amount_paise", "entry_type", "created_at"), phase=6),
    TablePlan("audit_logs", 10_000_000, ("id", "actor_id", "action", "entity", "before", "after", "at"), phase=11),
    TablePlan("notification_logs", 2_000_000, ("id", "channel", "recipient_hash", "status", "created_at"), phase=10),
    TablePlan("rider_locations", 5_000_000, ("rider_id", "location", "recorded_at"), phase=9),
)


def chunked(rows: Iterator[Row], size: int = CHUNK_SIZE) -> Iterator[list[Row]]:
    """Group a row stream into lists of `size` (the unit of one COPY call)."""
    batch: list[Row] = []
    for row in rows:
        batch.append(row)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


async def copy_table(conn: asyncpg.Connection, plan: TablePlan, count: int, faker: Faker) -> float:
    """Stream `count` rows into `plan.table` via COPY; returns rows/second."""
    factory = plan.factory or _not_yet(plan.table, plan.phase)
    started = time.perf_counter()
    for batch in chunked(factory(faker, count)):
        await conn.copy_records_to_table(plan.table, records=batch, columns=list(plan.columns))
    return count / max(time.perf_counter() - started, 1e-9)


def selected(only: Sequence[str] | None) -> list[TablePlan]:
    """Plans filtered by --only, preserving dependency order."""
    return [p for p in PLAN if not only or p.table in only]


def _dsn(settings: Settings) -> str:
    # asyncpg wants a plain postgres:// DSN; bulk load runs as the migrator role (owner of the tables).
    dsn = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    return dsn.replace("postgresql+asyncpg://", "postgresql://")


async def main_catalog(size: CatalogSize, seed: int, replace: bool) -> None:
    """Phase 3a catalog volume (see scripts/seed_catalog.py)."""
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: seed_bulk.py refuses to run with ENV=prod")
    conn = await asyncpg.connect(_dsn(settings))
    try:
        async with conn.transaction():
            if replace:
                await delete_seeded(conn)
            counts = await seed_catalog(conn, size, seed)
    finally:
        await conn.close()
    for table, n in counts.items():
        print(f"{table:26} {n:>10,}")


async def main_customers(customers: int, replace: bool) -> None:
    """Phase 5a-1 volume (see scripts/seed_customers.py)."""
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: seed_bulk.py refuses to run with ENV=prod")
    conn = await asyncpg.connect(_dsn(settings))
    try:
        async with conn.transaction():
            if replace:
                await seed_customers.delete_seeded(conn)
            counts = await seed_customers.seed_customers(conn, customers, guest_carts=customers // 4)
    finally:
        await conn.close()
    for table, n in counts.items():
        print(f"{table:26} {n:>10,}")


async def main_pricing(coupons: int, redemptions: int, replace: bool) -> None:
    """Phase 5a-2 volume (see scripts/seed_pricing.py)."""
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: seed_bulk.py refuses to run with ENV=prod")
    conn = await asyncpg.connect(_dsn(settings))
    try:
        async with conn.transaction():
            if replace:
                await seed_pricing.delete_seeded(conn)
            counts = await seed_pricing.seed_pricing(conn, coupons, redemptions)
    finally:
        await conn.close()
    for table, n in counts.items():
        print(f"{table:26} {n:>10,}")


async def main_orders(orders: int, replace: bool) -> None:
    """Phase 5b volume (see scripts/seed_orders.py)."""
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: seed_bulk.py refuses to run with ENV=prod")
    conn = await asyncpg.connect(_dsn(settings))
    try:
        async with conn.transaction():
            if replace:
                await seed_orders.delete_seeded(conn)
            counts = await seed_orders.seed_orders(conn, orders)
    finally:
        await conn.close()
    for table, n in counts.items():
        print(f"{table:26} {n:>10,}")


async def main(scale: float, only: Sequence[str] | None, dry_run: bool, seed: int) -> None:
    """Print the plan; unless --dry-run, load each table."""
    plans = selected(only)
    print(f"{'table':20} {'rows':>12}  phase")
    for plan in plans:
        print(f"{plan.table:20} {int(plan.rows_at_full_scale * scale):>12,}  {plan.phase}")
    if dry_run:
        return

    if Settings().ENV is Environment.PROD:
        raise SystemExit("error: seed_bulk.py refuses to run with ENV=prod")
    faker = Faker("en_IN")
    Faker.seed(seed)  # deterministic datasets make EXPLAIN before/after comparisons fair
    conn = await asyncpg.connect(_dsn(Settings()))
    try:
        for plan in plans:
            rate = await copy_table(conn, plan, int(plan.rows_at_full_scale * scale), faker)
            print(f"loaded {plan.table}: {rate:,.0f} rows/s")
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scale", type=float, default=0.01, help="1.0 = full SPEC volume (1M orders)")
    parser.add_argument("--only", type=lambda s: s.split(","), default=None, help="comma-separated table names")
    parser.add_argument("--dry-run", action="store_true", help="print the plan only")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--preset",
        choices=["catalog", "customers", "pricing", "orders"],
        default=None,
        help="catalog: 3a outlets + catalog; customers: 5a-1 customers, addresses, carts; pricing: 5a-2; orders: 5b",
    )
    parser.add_argument("--customers", type=int, default=100_000)
    parser.add_argument("--products", type=int, default=5000)
    parser.add_argument("--outlets", type=int, default=20)
    parser.add_argument("--orders", type=int, default=300_000)
    parser.add_argument("--coupons", type=int, default=500)
    parser.add_argument("--redemptions", type=int, default=200_000)
    parser.add_argument("--replace", action="store_true", help="delete previously seeded (tagged) rows first")
    args = parser.parse_args()
    if args.preset == "orders":
        asyncio.run(main_orders(args.orders, args.replace))
    elif args.preset == "pricing":
        asyncio.run(main_pricing(args.coupons, args.redemptions, args.replace))
    elif args.preset == "customers":
        asyncio.run(main_customers(args.customers, args.replace))
    elif args.preset == "catalog":
        asyncio.run(main_catalog(CatalogSize(outlets=args.outlets, products=args.products), args.seed, args.replace))
    else:
        asyncio.run(main(args.scale, args.only, args.dry_run, args.seed))
