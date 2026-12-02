"""
PURPOSE:    The morning low-stock digest (Phase 8c-2, ADR 0037; scheduled job `inventory.low_stock_digest`, hourly):
            each outlet whose LOCAL time is at or past INVENTORY_DIGEST_LOCAL_HOUR and that has no digest for its
            local date yet gets ONE `LowStockDigest` event listing what to reorder. The instant `StockLow` (one per
            crossing) is unchanged; the digest is the daily reminder of what is STILL low.
            The list is `purchasing.suggestions.suggestions()` itself (the single source of truth: what the reorder
            screen shows), plus each item's expired quantity so staff see usable vs expired.
LAYER:      modules / purchasing (application, batch job)
DEPENDS ON: purchasing.suggestions, purchasing.events, inventory.models (InventoryDigestRun), inventory.expiry,
            messaging.outbox, core.metrics
USED BY:    scheduler.registry (`inventory.low_stock_digest`), tests

DEDUPE: per outlet, ONE transaction: compute the list, INSERT inventory_digest_runs (outlet, local_date, kind)
  ON CONFLICT DO NOTHING RETURNING id, then the outbox row. No row returned = another run (a zombie leader, a
  rerun, a manual run) already did this day: nothing is written. Two concurrent runs: the second waits on the unique
  index until the first commits, then inserts nothing. An outlet with nothing low gets its run row (items = 0) and
  NO event. Rows are pruned by retention (`retention.inventory_digest_runs`).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.catalog import OutletStatus
from app.common.static_data.inventory import MAX_DIGEST_ENTRIES, DigestKind
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import INVENTORY_DIGESTS_SENT
from app.messaging.outbox import write_outbox_events
from app.modules.inventory.models import InventoryDigestRun
from app.modules.purchasing.events import low_stock_digest
from app.modules.purchasing.suggestions import Suggestion, suggestions

log = get_logger()

DUE = text("""
SELECT o.id, outlet_local_date(o.id) AS local_date
FROM outlets o
WHERE o.status = :active
  AND extract(hour FROM now() AT TIME ZONE o.timezone) >= :hour
  AND NOT EXISTS (
      SELECT 1 FROM inventory_digest_runs r
      WHERE r.outlet_id = o.id AND r.local_date = outlet_local_date(o.id) AND r.kind = :kind
  )
ORDER BY o.id
""")


@dataclass(slots=True)
class DigestRun:
    sent: int = 0  # events written
    empty: int = 0  # outlets with nothing low (run row, no event)
    skipped: int = 0  # already done by someone else (no row inserted)
    stopped: str | None = None
    outlets: list[str] = field(default_factory=list)


def digest_entry(s: Suggestion) -> dict[str, Any]:
    """One item of the digest (the same numbers as the reorder-suggestions route)."""
    return {
        "item_id": str(s.item.id),
        "code": s.item.code,
        "name": s.item.name,
        "unit": s.item.unit,
        "on_hand": s.stock.on_hand,
        "reserved": s.stock.reserved,
        "expired_qty": s.expired,
        "available": s.available,
        "reorder_level": s.stock.reorder_level,
        "par_level": s.stock.par_level,
        "target": s.target,
        "target_source": s.target_source.value,
        "on_order": s.on_order,
        "need": s.need,
        "packs": s.packs,
        "supplier_code": s.supplier_code if s.supplier_id is not None else None,
    }


async def digest_outlet(session: AsyncSession, outlet_id: uuid.UUID, local_date: date) -> int | None:
    """One outlet's digest in the caller's transaction: items listed, or None when this day was already done."""
    rows = await suggestions(session, outlet_id, limit=None)
    claimed = await session.scalar(
        insert(InventoryDigestRun)
        .values(id=uuid7(), outlet_id=outlet_id, local_date=local_date, kind=DigestKind.LOW_STOCK, items=len(rows))
        .on_conflict_do_nothing(index_elements=["outlet_id", "local_date", "kind"])
        .returning(InventoryDigestRun.id)
    )
    if claimed is None:
        return None
    if rows:
        entries = [digest_entry(s) for s in rows[:MAX_DIGEST_ENTRIES]]
        await write_outbox_events(
            session, [low_stock_digest(str(outlet_id), local_date, entries, total_count=len(rows))]
        )
    return len(rows)


async def run_low_stock_digest(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    still_leader: Callable[[], Awaitable[bool]] | None = None,
) -> DigestRun:
    """Every due outlet, one transaction each."""
    run = DigestRun()
    started = time.monotonic()
    async with factory() as session:
        due = (
            await session.execute(
                DUE,
                {
                    "active": OutletStatus.ACTIVE.value,
                    "hour": settings.INVENTORY_DIGEST_LOCAL_HOUR,
                    "kind": DigestKind.LOW_STOCK.value,
                },
            )
        ).all()
    for outlet_id, local_date in due:
        if time.monotonic() - started > settings.INVENTORY_JOB_MAX_RUNTIME_S:
            run.stopped = "max_runtime"
            break
        if still_leader is not None and not await still_leader():
            run.stopped = "not_leader"
            break
        async with factory() as session, session.begin():
            listed = await digest_outlet(session, outlet_id, local_date)
        if listed is None:
            run.skipped += 1
        elif listed:
            run.sent += 1
            run.outlets.append(str(outlet_id))
        else:
            run.empty += 1
    INVENTORY_DIGESTS_SENT.inc(run.sent)
    run.outlets = run.outlets[:20]
    log.info("inventory.low_stock_digest", sent=run.sent, empty=run.empty, skipped=run.skipped)
    return run
