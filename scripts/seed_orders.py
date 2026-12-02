"""
PURPOSE:    Phase 5b volume for the order / checkout EXPLAIN evidence: placed orders for the seeded customers (spread
            over a year, ~92 % DELIVERED, ~5 % CANCELLED / REJECTED, ~3 % still open), 1-4 lines each, the placement
            status-log row (+ a final one for closed orders), one terminal checkout saga per order (+ some FAILED
            ones), and idempotency keys for the last day. Server-side generate_series, tagged for --replace.
LAYER:      scripts
DEPENDS ON: asyncpg; the catalog + customers presets first (orders reference seeded customers / outlets / variants)
USED BY:    scripts/seed_bulk.py --preset orders [--orders 300000] [--replace]

RULE: refuses ENV=prod (checked by seed_bulk.py). Tag: orders.pricing_hash = SEED_HASH (64 x 'e').
"""

# ruff: noqa: S608 - SQL assembled only from module constants (no input); values are bound parameters
from __future__ import annotations

import asyncpg

SEED_HASH = "e" * 64
_STATUS = (
    "CASE WHEN g % 100 < 92 THEN 'DELIVERED' WHEN g % 100 < 95 THEN 'CANCELLED' WHEN g % 100 < 97 THEN 'REJECTED'"
    " WHEN g % 100 < 98 THEN 'PENDING' WHEN g % 100 < 99 THEN 'PREPARING' ELSE 'OUT_FOR_DELIVERY' END"
)


async def delete_seeded(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "DELETE FROM idempotency_keys WHERE resource_id IN"
        " (SELECT checkout_saga_id FROM orders WHERE pricing_hash = $1)",
        SEED_HASH,
    )
    await conn.execute("DELETE FROM checkout_sagas WHERE pricing_hash = $1", SEED_HASH)
    await conn.execute("DELETE FROM orders WHERE pricing_hash = $1", SEED_HASH)  # items + log cascade


async def seed_orders(conn: asyncpg.Connection, orders: int) -> dict[str, int]:
    if not await conn.fetchval("SELECT count(*) FROM customer_addresses WHERE is_default AND deleted_at IS NULL"):
        raise SystemExit("seed customers first: scripts/seed_bulk.py --preset customers")
    # orders: customer + default address round-robin, a random ACTIVE outlet, placed over the last 365 days
    await conn.execute(
        "WITH c AS (SELECT array_agg(customer_id ORDER BY customer_id) ids,"
        "                  array_agg(location ORDER BY customer_id) locs"
        "           FROM customer_addresses WHERE is_default AND deleted_at IS NULL),"
        " o AS (SELECT array_agg(id) ids FROM outlets WHERE status = 'ACTIVE' AND deleted_at IS NULL)"
        " INSERT INTO orders (id, customer_id, outlet_id, checkout_saga_id, status, channel, payment_method,"
        " payment_status, customer_name, address, delivery_location, outlet_gstin, outlet_state, place_of_supply_state,"
        " supply_kind, tax_mode, items_subtotal_paise, item_discount_paise, packaging_fee_paise, delivery_fee_paise,"
        " delivery_discount_paise, taxable_paise, cgst_paise, sgst_paise, igst_paise, grand_total_paise,"
        " wallet_applied_paise, payable_paise, rounding_strategy, pricing_hash, breakdown, placed_at, event_version,"
        " version, created_at, updated_at)"
        " SELECT gen_random_uuid(), c.ids[1 + g % array_length(c.ids, 1)], o.ids[1 + abs(hashtext('o' || g)) %"
        " array_length(o.ids, 1)], gen_random_uuid(), " + _STATUS + ", 'ONLINE', 'COD', 'PENDING', 'Seed buyer',"
        ' \'{"label": "Home", "line1": "Seed line", "city": "Bengaluru", "pincode": "560001",'
        " \"state_code\": \"29\"}'::jsonb, c.locs[1 + g % array_length(c.locs, 1)], '29ABCDE1234F1Z5', '29', '29',"
        " 'INTRA_STATE', 'INCLUSIVE', amt, 0, 1000, 3000, 0, amt + 4000 - (amt + 4000) * 500 / 10500,"
        " ((amt + 4000) * 500 / 10500) / 2, (amt + 4000) * 500 / 10500 - ((amt + 4000) * 500 / 10500) / 2, 0,"
        " amt + 4000, 0, amt + 4000, 'half_up', $2, '{}'::jsonb, ts, 1, 1, ts, ts"
        " FROM generate_series(1, $1::int) g, c, o,"
        " LATERAL (SELECT 10000 + abs(hashtext('a' || g)) % 90000 AS amt,"
        "          now() - interval '365 days' * (abs(hashtext('t' || g)) % 1000000) / 1000000.0 AS ts) x",
        orders,
        SEED_HASH,
    )
    await conn.execute(
        "WITH v AS (SELECT array_agg(id) ids FROM product_variants WHERE is_active)"
        " INSERT INTO order_items (order_id, line_no, variant_id, product_id, name, label, hsn, qty, unit_price_paise,"
        " gross_paise, discount_paise, net_paise, tax_rate_bps, taxable_paise, cgst_paise, sgst_paise, igst_paise,"
        " total_paise)"
        " SELECT o.id, n, v.ids[1 + abs(hashtext(o.id::text || n)) % array_length(v.ids, 1)], o.id, 'Seed dish',"
        " 'Regular', '9963', 1, 10000, 10000, 0, 10000, 500, 9524, 238, 238, 0, 10000"
        " FROM orders o CROSS JOIN v CROSS JOIN LATERAL generate_series(1, 1 + abs(hashtext(o.id::text)) % 4) n"
        " WHERE o.pricing_hash = $1",
        SEED_HASH,
    )
    await conn.execute(
        "INSERT INTO order_status_log (id, order_id, from_status, to_status, actor_type, reason, created_at)"
        " SELECT gen_random_uuid(), id, NULL, 'PENDING', 'CUSTOMER', 'placed', placed_at FROM orders"
        " WHERE pricing_hash = $1"
        " UNION ALL SELECT gen_random_uuid(), id, 'PENDING', status, 'SYSTEM', 'seed', placed_at + interval '40 min'"
        " FROM orders WHERE pricing_hash = $1 AND status <> 'PENDING'",
        SEED_HASH,
    )
    await conn.execute(
        "INSERT INTO checkout_sagas (id, customer_id, cart_id, cart_version, state, attempts, payment_method,"
        " order_id, snapshot, pricing_hash, deadline_at, created_at, updated_at)"
        " SELECT checkout_saga_id, customer_id, NULL, 1, 'COMPLETED', 4, 'COD', id, '{}'::jsonb, $1::varchar,"
        " placed_at + interval '10 min', placed_at, placed_at FROM orders WHERE pricing_hash = $1",
        SEED_HASH,
    )
    await conn.execute(  # ~3 % of attempts failed (coupon race, cart edited): FAILED sagas without an order
        "INSERT INTO checkout_sagas (id, customer_id, cart_id, cart_version, state, attempts, failure, payment_method,"
        " snapshot, pricing_hash, deadline_at, created_at, updated_at)"
        " SELECT gen_random_uuid(), customer_id, NULL, 1, 'FAILED', 3, 'COUPON_LIMIT_REACHED', 'COD', '{}'::jsonb,"
        " $1::varchar,"
        " placed_at, placed_at, placed_at FROM orders WHERE pricing_hash = $1 AND abs(hashtext(id::text)) % 33 = 0",
        SEED_HASH,
    )
    await conn.execute(  # keys of the last 24 h (older ones were pruned)
        "INSERT INTO idempotency_keys (id, customer_id, scope, key, request_hash, status, resource_id,"
        " response_status, response_body, created_at, expires_at)"
        " SELECT gen_random_uuid(), customer_id, 'checkout', 'seed-' || id, $1::varchar, 'COMPLETED',"
        " checkout_saga_id, 201,"
        " '{}'::jsonb, placed_at, placed_at + interval '24 hours' FROM orders"
        " WHERE pricing_hash = $1 AND placed_at > now() - interval '24 hours'",
        SEED_HASH,
    )
    await conn.execute("ANALYZE orders, order_items, order_status_log, checkout_sagas, idempotency_keys")
    counts: dict[str, int] = {}
    for table in ("orders", "order_items", "order_status_log", "checkout_sagas", "idempotency_keys"):
        counts[table] = int(await conn.fetchval(f"SELECT count(*) FROM {table}"))
    return counts
