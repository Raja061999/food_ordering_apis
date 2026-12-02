"""
PURPOSE:    The expiry watch (Phase 8c-2, ADR 0037; scheduled job `inventory.expiry_watch`, hourly): batches with stock
            left whose use-by date is near (SOON: within the item's warning window, else INVENTORY_EXPIRY_WARN_DAYS)
            or past (EXPIRED) get ONE alert per stage, as `BatchesExpiring` outbox events per outlet.
            ALERT-ONLY: nothing is written off (throwing food away is a person's call: EXPIRED wastage). That is safe
            because nothing can SELL expired stock any more (Part 0: holds count usable stock only, cooking takes
            usable batches first; `inventory.expiry` is the one definition).
LAYER:      modules / inventory (application, batch job)
DEPENDS ON: inventory.expiry (the SQL functions of migration 0038), inventory.events, inventory.valuation,
            messaging.outbox, core.metrics
USED BY:    scheduler.registry (`inventory.expiry_watch`), tests

HOW (each transaction = one chunk of INVENTORY_JOB_BATCH batches):
  1. ONE `WITH cand AS (SELECT ... FOR UPDATE OF b SKIP LOCKED LIMIT n) UPDATE ... SET expiry_alert_stage = target
     WHERE stage below target RETURNING ...`: the stage only moves forward (a missed run that skipped SOON jumps
     straight to EXPIRED), a batch a deduction is writing right now is SKIPPED until the next run (never waited
     for), a batch consumed to 0 is never a candidate;
  2. the outbox rows are written from that RETURNING in the SAME transaction: a crash before COMMIT loses neither
     the stage nor the alert (both roll back, the next run redoes them), after COMMIT both are there exactly once.
  Twenty overlapping runs (a zombie leader) still give one alert per (batch, stage): a row is locked by one run,
  and a run that sees it after a COMMIT re-checks the stage (EvalPlanQual) and drops it.
CONCURRENCY: no stock row lock (the job never changes a quantity); the batch row lock is SKIP LOCKED; the stage is
  not part of the ORM version, so a deduction's version CAS never fails because of the job. Statement and lock
  timeouts are the job's (SET LOCAL per transaction, scheduler engine); INVENTORY_JOB_MAX_RUNTIME_S caps a run and
  ctx.still_leader() is checked before every chunk.
PERF: ix_inventory_batches_expiry_watch (partial: stock left, a use-by date, EXPIRED not sent yet), range-bounded
  by the furthest local date on Earth (Pacific/Kiritimati, UTC+14) + the longest warning window: a sargable bound
  that no outlet's own date can exceed; the exact per-outlet predicate is applied on that small range.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.inventory import MAX_EXPIRY_ENTRIES, ExpiryStage
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import INVENTORY_EXPIRY_ALERTS, INVENTORY_EXPIRY_BACKLOG, OVERLAY_BUMP_FAILURES
from app.messaging.outbox import write_outbox_events
from app.modules.catalog.overlay_cache import BUMPER
from app.modules.inventory.events import batches_expiring
from app.modules.inventory.valuation import batch_value

log = get_logger()

# The furthest-ahead local date anywhere (UTC+14): no outlet's own date is later, so it bounds the index range.
_HORIZON = (
    "(now() AT TIME ZONE 'Pacific/Kiritimati')::date"
    " + greatest(CAST(:warn AS int), (SELECT coalesce(max(expiry_warn_days), 0) FROM inventory_items))"
)
_DUE = f"""
        b.qty_remaining > 0
    AND b.expires_on IS NOT NULL
    AND b.expiry_alert_stage <> 'EXPIRED'
    AND b.expires_on <= {_HORIZON}
    AND (
        inventory_batch_expired(b.expires_on, b.outlet_id)
        OR (b.expiry_alert_stage = 'NONE'
            AND b.expires_on <= outlet_local_date(b.outlet_id) + coalesce(i.expiry_warn_days, CAST(:warn AS int)))
    )
"""

ADVANCE = text(f"""
WITH cand AS (
    SELECT b.id,
           CASE WHEN inventory_batch_expired(b.expires_on, b.outlet_id) THEN 'EXPIRED' ELSE 'SOON' END AS target
    FROM inventory_batches b
    JOIN inventory_items i ON i.id = b.item_id
    WHERE {_DUE}
    ORDER BY b.expires_on, b.id
    LIMIT :n
    FOR UPDATE OF b SKIP LOCKED
)
UPDATE inventory_batches b
SET expiry_alert_stage = cand.target
FROM cand, inventory_items i
WHERE b.id = cand.id
  AND i.id = b.item_id
  AND (b.expiry_alert_stage = 'NONE' OR (b.expiry_alert_stage = 'SOON' AND cand.target = 'EXPIRED'))
RETURNING b.id, b.outlet_id, b.item_id, i.code, i.name, i.unit, b.expires_on, b.qty_remaining, b.qty_received,
          b.cost_paise, b.expiry_alert_stage AS stage, outlet_local_date(b.outlet_id) AS local_date
""")  # noqa: S608 - fixed SQL, no user input

BACKLOG = text(f"""
SELECT count(*) FROM inventory_batches b JOIN inventory_items i ON i.id = b.item_id
WHERE {_DUE} AND inventory_batch_expired(b.expires_on, b.outlet_id)
""")  # noqa: S608 - fixed SQL: expired batches with stock left whose EXPIRED alert is not out


@dataclass(slots=True)
class ExpiryRun:
    """What one run did."""

    soon: int = 0
    expired: int = 0
    events: int = 0
    chunks: int = 0
    stopped: str | None = None  # "max_runtime" / "not_leader": more may be left for the next run
    backlog: int = 0  # expired, stock left, EXPIRED alert not out (after the run)
    outlets: list[str] = field(default_factory=list)


def _entry(row: Any) -> dict[str, Any]:
    return {
        "batch_id": str(row.id),
        "item_id": str(row.item_id),
        "code": row.code,
        "name": row.name,
        "unit": row.unit,
        "expires_on": row.expires_on.isoformat(),
        "qty_remaining": row.qty_remaining,
        "value_paise": batch_value(row.qty_remaining, row.qty_received, row.cost_paise),  # None: unknown, never 0
    }


async def _chunk(session: AsyncSession, settings: Settings) -> Sequence[Any]:
    """Advance one chunk and write its alerts (the caller's transaction)."""
    rows = (
        await session.execute(ADVANCE, {"warn": settings.INVENTORY_EXPIRY_WARN_DAYS, "n": settings.INVENTORY_JOB_BATCH})
    ).all()
    groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in rows:
        groups[(str(row.outlet_id), row.stage)].append(row)
    events = []
    for (outlet_id, stage), batch in sorted(groups.items()):
        batch.sort(key=lambda r: (r.expires_on, r.code, str(r.id)))
        entries = [_entry(r) for r in batch[:MAX_EXPIRY_ENTRIES]]
        events.append(batches_expiring(outlet_id, stage, batch[0].local_date, entries, total_count=len(batch)))
    if events:
        await write_outbox_events(session, events)
    return rows


async def run_expiry_watch(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    still_leader: Callable[[], Awaitable[bool]] | None = None,
) -> ExpiryRun:
    """Advance every due batch's stage, chunk by chunk, until none is left (or the run is capped)."""
    run = ExpiryRun()
    started = time.monotonic()
    seen: set[str] = set()
    while True:
        if time.monotonic() - started > settings.INVENTORY_JOB_MAX_RUNTIME_S:
            run.stopped = "max_runtime"
            break
        if still_leader is not None and not await still_leader():
            run.stopped = "not_leader"
            break
        async with factory() as session, session.begin():
            rows = await _chunk(session, settings)
            bumper = session.info.get(BUMPER)
        # 8c-3b: AFTER the chunk's commit, bump the outlets where a batch WITH STOCK just reached EXPIRED: its stock
        # left free stock at the use-by midnight (no write did that), so the cached overlay may be stale until its TTL;
        # this shortens that window to the job's period (hourly). Over-bumping is fine.
        expired_at = {str(r.outlet_id) for r in rows if r.stage == ExpiryStage.EXPIRED and r.qty_remaining > 0}
        if expired_at:
            if bumper is not None:
                await bumper.bump(dict.fromkeys(expired_at, "expiry"))
            else:
                OVERLAY_BUMP_FAILURES.labels(cause="no_bumper").inc(len(expired_at))
        run.chunks += 1
        for row in rows:
            seen.add(str(row.outlet_id))
            if row.stage == ExpiryStage.EXPIRED:
                run.expired += 1
            else:
                run.soon += 1
        run.events += len({(str(r.outlet_id), r.stage) for r in rows})
        if len(rows) < settings.INVENTORY_JOB_BATCH:
            break
    INVENTORY_EXPIRY_ALERTS.labels(stage=ExpiryStage.SOON.value).inc(run.soon)
    INVENTORY_EXPIRY_ALERTS.labels(stage=ExpiryStage.EXPIRED.value).inc(run.expired)
    async with factory() as session:
        run.backlog = int(await session.scalar(BACKLOG, {"warn": settings.INVENTORY_EXPIRY_WARN_DAYS}) or 0)
    INVENTORY_EXPIRY_BACKLOG.set(run.backlog)
    run.outlets = sorted(seen)[:20]
    log.info("inventory.expiry_watch", soon=run.soon, expired=run.expired, events=run.events, backlog=run.backlog)
    return run
