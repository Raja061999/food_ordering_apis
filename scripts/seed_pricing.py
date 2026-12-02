"""
PURPOSE:    Phase 5a-2 volume for the priced-cart EXPLAIN evidence: weekly opening windows for every ACTIVE outlet,
            holidays (past and future), coupons with CATEGORY / PRODUCT scopes, coupon redemptions spread over the
            seeded customers (REDEEMED, RESERVED, RELEASED), and coupons attached to ~20 % of the ACTIVE customer
            carts. Generated server-side with generate_series; tagged so --replace removes it.
LAYER:      scripts
DEPENDS ON: asyncpg; the catalog and customers presets first
USED BY:    scripts/seed_bulk.py --preset pricing [--coupons 500] [--redemptions 200000] [--replace]

RULE: refuses ENV=prod (checked by seed_bulk.py). Tags: coupon codes 'SEEDP%', holiday reason 'seed-bulk'.
"""

# ruff: noqa: S608 - SQL assembled only from module constants (no input); values are bound parameters
from __future__ import annotations

import asyncpg

CODE_PREFIX = "SEEDP"
HOLIDAY_REASON = "seed-bulk"


async def delete_seeded(conn: asyncpg.Connection) -> None:
    """Remove the tagged rows (redemptions first: their FK to coupons is RESTRICT)."""
    await conn.execute(
        "UPDATE carts SET applied_coupon_id = NULL WHERE applied_coupon_id IN"
        " (SELECT id FROM coupons WHERE code LIKE $1)",
        CODE_PREFIX + "%",
    )
    await conn.execute(
        "DELETE FROM coupon_redemptions WHERE coupon_id IN (SELECT id FROM coupons WHERE code LIKE $1)",
        CODE_PREFIX + "%",
    )
    await conn.execute("DELETE FROM coupons WHERE code LIKE $1", CODE_PREFIX + "%")
    await conn.execute("DELETE FROM outlet_holidays WHERE reason = $1", HOLIDAY_REASON)


async def seed_pricing(conn: asyncpg.Connection, coupons: int, redemptions: int) -> dict[str, int]:
    if not await conn.fetchval("SELECT count(*) FROM carts WHERE customer_id IS NOT NULL"):
        raise SystemExit("seed customers first: scripts/seed_bulk.py --preset customers")
    # two windows a day (lunch, dinner running past midnight) for every ACTIVE outlet; idempotent on the unique key
    await conn.execute(
        "INSERT INTO outlet_timings (id, outlet_id, weekday, opens_at, closes_at)"
        " SELECT gen_random_uuid(), o.id, d, w.opens, w.closes"
        " FROM outlets o CROSS JOIN generate_series(0, 6) d"
        " CROSS JOIN (VALUES (time '11:00', time '15:30'), (time '18:30', time '01:00')) w(opens, closes)"
        " WHERE o.status = 'ACTIVE' AND o.deleted_at IS NULL"
        " ON CONFLICT DO NOTHING"
    )
    # ~2 years of holidays: one every 30 days per outlet
    await conn.execute(
        "INSERT INTO outlet_holidays (id, outlet_id, day, reason)"
        " SELECT gen_random_uuid(), o.id, current_date - 365 + 30 * k + (abs(hashtext(o.id::text)) % 30), $1"
        " FROM outlets o CROSS JOIN generate_series(0, 24) k"
        " ON CONFLICT DO NOTHING",
        HOLIDAY_REASON,
    )
    await conn.execute(
        "INSERT INTO coupons (id, code, name, description, type, percent_bps, flat_paise, min_order_paise,"
        " total_usage_limit, per_user_limit, stackable, priority, status, targeted, first_order_only,"
        " valid_from, valid_to)"
        " SELECT gen_random_uuid(), $1 || lpad(g::text, 5, '0'), 'Seed coupon ' || g, '',"
        " CASE WHEN g % 3 = 0 THEN 'FLAT' ELSE 'PERCENT' END,"
        " CASE WHEN g % 3 = 0 THEN NULL ELSE 500 + 100 * (g % 20) END,"
        " CASE WHEN g % 3 = 0 THEN 5000 ELSE NULL END,"
        " 10000 * (g % 5), NULL, 1 + g % 3, false, g % 10, 'ACTIVE', false, false,"
        " now() - interval '30 days', now() + interval '60 days'"
        " FROM generate_series(1, $2::int) g",
        CODE_PREFIX,
        coupons,
    )
    # every other coupon is scoped to 1-3 categories and 1-3 products
    await conn.execute(
        "WITH c AS (SELECT id, row_number() OVER (ORDER BY code) n FROM coupons WHERE code LIKE $1),"
        " cat AS (SELECT array_agg(id) ids FROM categories), pr AS (SELECT array_agg(id) ids FROM products)"
        " INSERT INTO coupon_scopes (id, coupon_id, scope_type, target_id)"
        " SELECT gen_random_uuid(), c.id, s.kind,"
        " CASE s.kind WHEN 'CATEGORY' THEN cat.ids[1 + abs(hashtext(c.id::text || k)) % array_length(cat.ids, 1)]"
        " ELSE pr.ids[1 + abs(hashtext(c.id::text || k)) % array_length(pr.ids, 1)] END"
        " FROM c, cat, pr, (VALUES ('CATEGORY'), ('PRODUCT')) s(kind), generate_series(1, 1 + c.n::int % 3) k"
        " WHERE c.n % 2 = 0 ON CONFLICT DO NOTHING",
        CODE_PREFIX + "%",
    )
    await conn.execute(
        "WITH c AS (SELECT array_agg(id) ids FROM coupons WHERE code LIKE $1),"
        " cu AS (SELECT array_agg(id) ids FROM customers WHERE deleted_at IS NULL)"
        " INSERT INTO coupon_redemptions (id, coupon_id, customer_id, order_ref, idempotency_key, state,"
        " item_discount_paise, delivery_discount_paise, amount_paise, engine_version, rounding_strategy,"
        " reserved_at, expires_at, redeemed_at, released_at, release_reason)"
        " SELECT gen_random_uuid(), c.ids[1 + abs(hashtext('c' || g)) % array_length(c.ids, 1)],"
        " cu.ids[1 + abs(hashtext('u' || g)) % array_length(cu.ids, 1)], 'seed-' || g, 'seed-' || g,"
        " s.state, 1000, 0, 1000, 'seed', 'half_up', now() - interval '10 days', now() + interval '15 minutes',"
        " CASE s.state WHEN 'REDEEMED' THEN now() - interval '9 days' END,"
        " CASE s.state WHEN 'RELEASED' THEN now() - interval '9 days' END,"
        " CASE s.state WHEN 'RELEASED' THEN 'EXPIRED' END"
        " FROM c, cu, generate_series(1, $2::int) g,"
        " LATERAL (SELECT CASE WHEN g % 10 < 7 THEN 'REDEEMED' WHEN g % 10 < 8 THEN 'RESERVED' ELSE 'RELEASED' END"
        "          AS state) s",
        CODE_PREFIX + "%",
        redemptions,
    )
    # RULE: the counters ARE the limit checks (ADR 0013): set them from the rows just inserted, as
    # verify_coupon_counters recounts them (found in 6a Part 0: seeded coupons had 0 / 0 next to their uses)
    await conn.execute(
        "UPDATE coupons c SET reserved_count = r.reserved, redeemed_count = r.redeemed"
        " FROM (SELECT coupon_id, count(*) FILTER (WHERE state = 'RESERVED') AS reserved,"
        "              count(*) FILTER (WHERE state = 'REDEEMED') AS redeemed"
        "         FROM coupon_redemptions GROUP BY coupon_id) r"
        " WHERE r.coupon_id = c.id AND c.code LIKE $1",
        CODE_PREFIX + "%",
    )
    # attach a coupon to ~20 % of ACTIVE customer carts (advisory reference, like PUT /cart/coupon)
    await conn.execute(
        "WITH c AS (SELECT array_agg(id) ids FROM coupons WHERE code LIKE $1)"
        " UPDATE carts k SET applied_coupon_id = c.ids[1 + abs(hashtext(k.id::text)) % array_length(c.ids, 1)]"
        " FROM c WHERE k.customer_id IS NOT NULL AND k.status = 'ACTIVE' AND abs(hashtext(k.id::text || 'p')) % 5 = 0",
        CODE_PREFIX + "%",
    )
    await conn.execute("ANALYZE outlet_timings, outlet_holidays, coupons, coupon_scopes, coupon_redemptions, carts")
    counts: dict[str, int] = {}
    for table in ("outlet_timings", "outlet_holidays", "coupons", "coupon_scopes", "coupon_redemptions"):
        counts[table] = int(await conn.fetchval(f"SELECT count(*) FROM {table}"))
    counts["carts with a coupon"] = int(
        await conn.fetchval("SELECT count(*) FROM carts WHERE applied_coupon_id IS NOT NULL")
    )
    return counts
