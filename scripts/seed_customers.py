"""
PURPOSE:    Phase 5a-1 volume for EXPLAIN evidence: customers, delivery addresses (1-3 each, the first is the default)
            around Bengaluru, ACTIVE customer carts (~30 % of customers, 1-8 lines of seeded variants) and guest carts.
            Generated server-side with generate_series (no Python row loop), tagged so --replace can remove them.
LAYER:      scripts
DEPENDS ON: asyncpg; a seeded catalog (`seed_bulk.py --preset catalog`) for outlets and variants
USED BY:    scripts/seed_bulk.py --preset customers [--customers 100000] [--replace]

RULE: refuses ENV=prod (checked by seed_bulk.py). Every seeded customer's name is SEED_NAME (the --replace tag).
"""

# ruff: noqa: S608 - SQL assembled only from module constants (no input); values are bound parameters
from __future__ import annotations

import asyncpg

SEED_NAME = "seed-bulk customer"

# UUIDv7-shaped id from a timestamp expression + row number (time-ordered like the app's ids)
_V7 = (
    "(lpad(to_hex((extract(epoch FROM {ts}) * 1000)::bigint), 12, '0') || '7' || substr(md5({k}::text), 1, 3)"
    " || '8' || substr(md5({k}::text || 'x'), 1, 15))::uuid"
)


async def delete_seeded(conn: asyncpg.Connection) -> None:
    """Remove previously seeded customers (addresses / carts cascade) and seeded guest carts."""
    await conn.execute("DELETE FROM carts WHERE guest_token_hash LIKE 'seed%'")
    await conn.execute("DELETE FROM customers WHERE name = $1", SEED_NAME)


async def seed_customers(conn: asyncpg.Connection, customers: int, guest_carts: int) -> dict[str, int]:
    """Insert the volume; returns rows per table."""
    outlets = await conn.fetchval("SELECT count(*) FROM outlets WHERE status = 'ACTIVE' AND deleted_at IS NULL")
    variants = await conn.fetchval("SELECT count(*) FROM product_variants WHERE is_active")
    if not outlets or not variants:
        raise SystemExit("seed the catalog first: scripts/seed_bulk.py --preset catalog")
    ts = "(now() - interval '365 days' + interval '365 days' * g / $1::int)"
    await conn.execute(
        "INSERT INTO customers (id, phone, name, status, created_at, updated_at, token_version)"
        f" SELECT {_V7.format(ts=ts, k='g')}, '+917' || lpad(g::text, 9, '0'), $2, 'ACTIVE', {ts}, {ts}, 1"
        " FROM generate_series(1, $1::int) g",
        customers,
        SEED_NAME,
    )
    # 1-3 addresses per customer; n = 1 is the default; points spread over Bengaluru
    await conn.execute(
        "INSERT INTO customer_addresses (id, customer_id, label, line1, city, pincode, state_code, location,"
        " is_default, created_at, updated_at)"
        f" SELECT {_V7.format(ts='c.created_at + n * interval ' + chr(39) + '1 day' + chr(39), k='c.id::text || n')},"
        " c.id, CASE n WHEN 1 THEN 'Home' WHEN 2 THEN 'Office' ELSE 'Other' END, 'Seed line ' || n, 'Bengaluru',"
        " '5600' || lpad((abs(hashtext(c.id::text)) % 99)::text, 2, '0'), '29',"
        " ST_SetSRID(ST_MakePoint(77.50 + random() * 0.25, 12.85 + random() * 0.25), 4326)::geography,"
        " n = 1, c.created_at + n * interval '1 day', c.created_at + n * interval '1 day'"
        " FROM customers c CROSS JOIN LATERAL generate_series(1, 1 + abs(hashtext(c.id::text)) % 3) n"
        " WHERE c.name = $1",
        SEED_NAME,
    )
    # ACTIVE carts for ~30 % of the customers, bound to a random ACTIVE outlet
    await conn.execute(
        "WITH o AS (SELECT array_agg(id) ids FROM outlets WHERE status = 'ACTIVE' AND deleted_at IS NULL)"
        " INSERT INTO carts (id, customer_id, outlet_id, status, expires_at, version, created_at, updated_at)"
        f" SELECT {_V7.format(ts='now()', k='c.id')}, c.id,"
        " o.ids[1 + abs(hashtext(c.id::text || 'o')) % array_length(o.ids, 1)], 'ACTIVE',"
        " now() + interval '30 days', 1, now(), now()"
        " FROM customers c, o WHERE c.name = $1 AND abs(hashtext(c.id::text || 'c')) % 10 < 3",
        SEED_NAME,
    )
    await conn.execute(
        "WITH v AS (SELECT array_agg(id) ids FROM product_variants WHERE is_active)"
        " INSERT INTO cart_items (cart_id, variant_id, qty)"
        " SELECT DISTINCT ON (k.id, v.ids[1 + abs(hashtext(k.id::text || n)) % array_length(v.ids, 1)])"
        " k.id, v.ids[1 + abs(hashtext(k.id::text || n)) % array_length(v.ids, 1)], 1 + n % 3"
        " FROM carts k CROSS JOIN v CROSS JOIN LATERAL generate_series(1, 1 + abs(hashtext(k.id::text)) % 8) n"
        " JOIN customers c ON c.id = k.customer_id AND c.name = $1",
        SEED_NAME,
    )
    await conn.execute(
        "INSERT INTO carts (id, guest_token_hash, status, expires_at, version, created_at, updated_at)"
        f" SELECT {_V7.format(ts='now()', k='g')}, 'seed' || lpad(g::text, 12, '0') || md5(g::text),"
        " 'ACTIVE', now() + interval '7 days', 1, now(), now() FROM generate_series(1, $1::int) g",
        guest_carts,
    )
    await conn.execute("ANALYZE customers, customer_addresses, carts, cart_items")
    counts: dict[str, int] = {}
    for table in ("customers", "customer_addresses", "carts", "cart_items"):
        counts[table] = int(await conn.fetchval(f"SELECT count(*) FROM {table}"))
    return counts
