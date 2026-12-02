"""
PURPOSE:    The inventory valuation report (Phase 8c-2, ADR 0037), costing method BATCH_COST: each batch is worth its
            remaining x its cost / its received quantity, rounded half up ONCE per batch (the same integer rule as
            inventory.valuation.batch_value and the 8c-1 losses), so an item's value = the sum of its batches and an
            outlet's = the sum of its items, exactly.
            - outlet report: per item on_hand, USABLE (unexpired) costed qty + value, usable uncosted qty, EXPIRED
              qty + value reported separately (not a usable asset), unbatched_qty (on_hand - batches; expected 0),
              keyset by item code; totals from a separate aggregate over the FULL set (never the page);
            - head-office summary: per-outlet totals only, keyset by outlet code, limited to the outlets where the
              caller holds inventory:valuation_read (another outlet is simply absent).
            Pages are NOT a point-in-time snapshot: each request reads committed data at its own moment (stock moves
            between pages; the totals are consistent with themselves, computed in one statement).
LAYER:      modules / inventory (read model)
DEPENDS ON: inventory tables, inventory.expiry (inventory_batch_expired), rbac OutletScope
USED BY:    inventory.router_admin (valuation routes), tests
PERF: fixed statement count whatever the number of items: the page (one statement), the totals (one statement);
      batches by ix_inventory_batches_open (outlet, item, ...) WHERE qty_remaining > 0.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.rbac.effective import OutletScope

COSTING_METHOD = "BATCH_COST"

# ONE batch's value in SQL: batch_value's integers (half up, once); numeric so 2 x qty x cost never overflows.
BATCH_VALUE_SQL = (
    "CASE WHEN b.cost_paise IS NULL THEN NULL"
    " ELSE div(2 * b.qty_remaining::numeric * b.cost_paise + b.qty_received, 2 * b.qty_received)::bigint END"
)

# Per item of ONE outlet (:outlet): the batch aggregation both the page and the totals read.
_ITEMS = f"""
items AS (
    SELECT i.id AS item_id, i.code, i.name, i.unit, s.on_hand AS on_hand_qty,
           coalesce(sum(b.qty_remaining) FILTER (WHERE NOT b.expired AND b.v IS NOT NULL), 0) AS usable_costed_qty,
           coalesce(sum(b.v) FILTER (WHERE NOT b.expired), 0) AS usable_value_paise,
           coalesce(sum(b.qty_remaining) FILTER (WHERE NOT b.expired AND b.v IS NULL), 0) AS uncosted_qty,
           coalesce(sum(b.qty_remaining) FILTER (WHERE b.expired), 0) AS expired_qty,
           coalesce(sum(b.v) FILTER (WHERE b.expired), 0) AS expired_value_paise,
           coalesce(sum(b.qty_remaining) FILTER (WHERE b.expired AND b.v IS NULL), 0) AS expired_uncosted_qty,
           s.on_hand - coalesce(sum(b.qty_remaining), 0) AS unbatched_qty
    FROM inventory_stock s
    JOIN inventory_items i ON i.id = s.item_id
    LEFT JOIN LATERAL (
        SELECT b.qty_remaining, inventory_batch_expired(b.expires_on, b.outlet_id) AS expired, {BATCH_VALUE_SQL} AS v
        FROM inventory_batches b
        WHERE b.outlet_id = s.outlet_id AND b.item_id = s.item_id AND b.qty_remaining > 0
    ) b ON true
    WHERE s.outlet_id = :outlet
    GROUP BY i.id, i.code, i.name, i.unit, s.on_hand
    HAVING s.on_hand <> 0 OR count(b.qty_remaining) > 0
)"""  # noqa: S608 - fixed SQL fragments, no user input

PAGE = text(f"WITH {_ITEMS} SELECT * FROM items WHERE code > :after ORDER BY code LIMIT :n")  # noqa: S608
TOTALS = text(f"""
WITH {_ITEMS}
SELECT count(*) AS items,
       coalesce(sum(usable_value_paise), 0) AS usable_value_paise,
       coalesce(sum(expired_value_paise), 0) AS expired_value_paise,
       count(*) FILTER (WHERE uncosted_qty > 0 OR expired_uncosted_qty > 0) AS items_with_uncosted,
       count(*) FILTER (WHERE expired_qty > 0) AS items_with_expired,
       count(*) FILTER (WHERE unbatched_qty <> 0) AS items_unbatched
FROM items
""")  # noqa: S608 - fixed SQL

# Head office: per outlet, the same batch values summed (no per-item rows), the page of outlets first.
SUMMARY = text(f"""
WITH page AS (
    SELECT o.id, o.code, o.name FROM outlets o
    WHERE o.code > :after
      AND (CAST(:everywhere AS boolean) OR o.id = ANY(CAST(:only AS uuid[])))
      AND NOT (o.id = ANY(CAST(:exclude AS uuid[])))
    ORDER BY o.code
    LIMIT :n
)
SELECT p.id AS outlet_id, p.code, p.name,
       coalesce(sum(b.v) FILTER (WHERE NOT b.expired), 0) AS usable_value_paise,
       coalesce(sum(b.v) FILTER (WHERE b.expired), 0) AS expired_value_paise,
       count(DISTINCT b.item_id) FILTER (WHERE b.v IS NULL) AS items_with_uncosted,
       count(DISTINCT b.item_id) FILTER (WHERE b.expired) AS items_with_expired,
       count(DISTINCT b.item_id) AS items_with_batches
FROM page p
LEFT JOIN LATERAL (
    SELECT b.item_id, b.qty_remaining, inventory_batch_expired(b.expires_on, b.outlet_id) AS expired,
           {BATCH_VALUE_SQL} AS v
    FROM inventory_batches b
    WHERE b.outlet_id = p.id AND b.qty_remaining > 0
) b ON true
GROUP BY p.id, p.code, p.name
ORDER BY p.code
""")  # noqa: S608 - fixed SQL


@dataclass(frozen=True, slots=True)
class ValuationPage:
    items: list[dict[str, Any]]
    totals: dict[str, int]
    next_after: str | None


async def outlet_valuation(
    session: AsyncSession, outlet_id: uuid.UUID, *, after: str | None, limit: int
) -> ValuationPage:
    """One page of the outlet's items (by code) + the totals over every item (two statements)."""
    rows = (await session.execute(PAGE, {"outlet": outlet_id, "after": after or "", "n": limit + 1})).mappings().all()
    totals = (await session.execute(TOTALS, {"outlet": outlet_id})).mappings().one()
    items = [{**dict(r), "costing_method": COSTING_METHOD} for r in rows[:limit]]
    return ValuationPage(
        items=items,
        totals={k: int(v) for k, v in totals.items()},
        next_after=items[-1]["code"] if len(rows) > limit else None,
    )


async def valuation_summary(
    session: AsyncSession, scope: OutletScope, *, after: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """Per-outlet totals for the outlets `scope` covers, keyset by outlet code (one statement)."""
    params = {
        "after": after or "",
        "n": limit + 1,
        "everywhere": scope.only is None,
        "only": [uuid.UUID(o) for o in scope.only or ()],
        "exclude": [uuid.UUID(o) for o in scope.exclude],
    }
    rows = [dict(r) for r in (await session.execute(SUMMARY, params)).mappings().all()]
    page = [{**r, "costing_method": COSTING_METHOD} for r in rows[:limit]]
    return page, (page[-1]["code"] if len(rows) > limit else None)
