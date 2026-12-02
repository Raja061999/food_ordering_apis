"""
PURPOSE:    Verify the inventory books (Phase 8c-2, ADR 0037), report-only:
            - unbatched: a stock row whose on_hand differs from the sum of its batches' remaining (the valuation
              report's `unbatched_qty`; every movement writes both under the stock row lock, so this must be 0);
            - unheld: a stock row whose reserved differs from the sum of its HELD hold lines.
            Feeds inventory_unbatched_drift_items (alert) and scripts/verify_inventory.py (exit 1 on a problem).
LAYER:      modules / inventory (ops)
DEPENDS ON: inventory tables
USED BY:    scheduler.registry (`inventory.verify`, daily), scripts/verify_inventory.py, tests
PERF: two grouped full scans (off-peak, daily, the job's longer statement timeout).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

UNBATCHED = text("""
SELECT s.outlet_id, s.item_id, s.on_hand, coalesce(b.total, 0) AS batched
FROM inventory_stock s
LEFT JOIN (
    SELECT outlet_id, item_id, sum(qty_remaining) AS total FROM inventory_batches GROUP BY outlet_id, item_id
) b ON b.outlet_id = s.outlet_id AND b.item_id = s.item_id
WHERE s.on_hand <> coalesce(b.total, 0)
ORDER BY s.outlet_id, s.item_id
LIMIT 1000
""")

UNHELD = text("""
SELECT s.outlet_id, s.item_id, s.reserved, coalesce(h.total, 0) AS held
FROM inventory_stock s
LEFT JOIN (
    SELECT h.outlet_id, l.item_id, sum(l.qty) AS total
    FROM stock_hold_lines l JOIN stock_holds h ON h.id = l.hold_id
    WHERE h.status = 'HELD'
    GROUP BY h.outlet_id, l.item_id
) h ON h.outlet_id = s.outlet_id AND h.item_id = s.item_id
WHERE s.reserved <> coalesce(h.total, 0)
ORDER BY s.outlet_id, s.item_id
LIMIT 1000
""")


@dataclass(frozen=True, slots=True)
class InventoryProblem:
    check: str  # unbatched | unheld
    ref: str  # outlet_id/item_id
    detail: str


async def verify_inventory(session: AsyncSession) -> list[InventoryProblem]:
    problems = [
        InventoryProblem("unbatched", f"{r.outlet_id}/{r.item_id}", f"on_hand {r.on_hand} != batches {r.batched}")
        for r in (await session.execute(UNBATCHED)).all()
    ]
    problems += [
        InventoryProblem("unheld", f"{r.outlet_id}/{r.item_id}", f"reserved {r.reserved} != held {r.held}")
        for r in (await session.execute(UNHELD)).all()
    ]
    return problems
