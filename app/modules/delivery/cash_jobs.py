"""
PURPOSE:    The rider COD cash jobs (9c-1, ADR 0043):
            - `delivery.cash_aging` (hourly): riders holding cash longer than RIDER_CASH_MAX_HOLD_HOURS are flagged
              ONCE per holding (cash_hold_alerted_at; cleared when the balance returns to 0) and alerted as ONE capped
              RiderCashHeldTooLong outbox event per outlet (rider ids only, at most HELD_TOO_LONG_EVENT_MAX_RIDERS,
              the exact total); gauges riders_holding_cash / riders_cash_held_too_long for the alert rules.
            - `delivery.cash_verify` (daily) + scripts/verify_rider_cash.py: READ-ONLY recount of the stored balances
              from the ledger and of every link (collection = the order's cash due, deposit = its drawer movement,
              reversal = the exact negative, a zero balance holds no HELD collection); gauge rider_cash_drift.
LAYER:      modules / delivery (batch jobs)
DEPENDS ON: delivery (models, events), messaging.outbox, core.metrics
USED BY:    scheduler.registry, scripts/verify_rider_cash.py, tests

AGING: ONE `WITH cand AS (SELECT ... FOR UPDATE SKIP LOCKED LIMIT n) UPDATE riders ... RETURNING` per chunk and the
outbox rows from that RETURNING in the SAME transaction: an alert and its flag commit together or not at all. A rider
a deposit / delivery is changing right now is SKIPPED (never waited for) and picked up by the next run. The flag is
not part of the ORM version, so a concurrent deposit's compare-and-set never fails because of the job.
PERF: ix_riders_cash_aging (partial: holding, not alerted); the gauges are one aggregate over ix_riders_holding_cash.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.rider_cash import HELD_TOO_LONG_EVENT_MAX_RIDERS
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import RIDER_CASH_HELD_TOO_LONG_ALERTS, RIDERS_CASH_HELD_TOO_LONG, RIDERS_HOLDING_CASH
from app.messaging.outbox import write_outbox_events
from app.modules.delivery.events import held_too_long_event

log = get_logger()

FLAG = text("""
WITH cand AS (
    SELECT id FROM riders
    WHERE cash_held_since IS NOT NULL AND cash_hold_alerted_at IS NULL
      AND cash_held_since < now() - make_interval(hours => :h)
    ORDER BY cash_held_since
    LIMIT :n
    FOR UPDATE SKIP LOCKED
)
UPDATE riders r SET cash_hold_alerted_at = now()
FROM cand
WHERE r.id = cand.id  -- FOR UPDATE re-evaluates the CTE's filter on the newest row version: no second check
RETURNING r.id, r.home_outlet_id
""")

GAUGES = text("""
SELECT count(*) AS holding,
       count(*) FILTER (WHERE cash_held_since < now() - make_interval(hours => :h)) AS too_long
FROM riders WHERE cash_in_hand_paise > 0
""")


@dataclass(slots=True)
class AgingRun:
    flagged: int = 0
    events: int = 0
    holding: int = 0
    too_long: int = 0
    outlets: list[str] = field(default_factory=list)


async def run_cash_aging(factory: async_sessionmaker[AsyncSession], settings: Settings) -> AgingRun:
    """Flag + alert the riders newly past the hold limit (capped per run), then refresh the gauges."""
    run = AgingRun()
    hours = settings.RIDER_CASH_MAX_HOLD_HOURS
    async with factory() as session, session.begin():
        rows = (await session.execute(FLAG, {"h": hours, "n": settings.RIDER_CASH_ALERT_MAX_PER_RUN})).all()
        by_outlet: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            by_outlet[str(row.home_outlet_id)].append(str(row.id))
        events = [
            held_too_long_event(outlet, sorted(ids)[:HELD_TOO_LONG_EVENT_MAX_RIDERS], len(ids), hours)
            for outlet, ids in sorted(by_outlet.items())
        ]
        if events:
            await write_outbox_events(session, events)
    run.flagged, run.events, run.outlets = len(rows), len(events), sorted(by_outlet)[:20]
    async with factory() as session:
        g = (await session.execute(GAUGES, {"h": hours})).one()
    run.holding, run.too_long = int(g.holding), int(g.too_long)
    RIDER_CASH_HELD_TOO_LONG_ALERTS.inc(run.flagged)
    RIDERS_HOLDING_CASH.set(run.holding)
    RIDERS_CASH_HELD_TOO_LONG.set(run.too_long)
    if run.flagged:
        log.warning("delivery.cash_held_too_long", flagged=run.flagged, outlets=len(by_outlet), hours=hours)
    return run


# ---------------------------------------------------------------------------------------------- verification
@dataclass(frozen=True, slots=True)
class CashProblem:
    check: str
    ref: str
    detail: str


CHECKS: dict[str, str] = {
    # the stored balances = the sums of the ledger
    "balance": """
        SELECT r.id::text AS ref,
               format('cash %s != ledger %s, shortfall %s != ledger %s', r.cash_in_hand_paise, coalesce(l.cash, 0),
                      r.shortfall_open_paise, coalesce(l.short, 0)) AS detail
        FROM riders r
        LEFT JOIN (SELECT rider_id, sum(amount_paise) AS cash, sum(shortfall_paise) AS short
                   FROM rider_cash_ledger GROUP BY rider_id) l ON l.rider_id = r.id
        WHERE r.cash_in_hand_paise <> coalesce(l.cash, 0) OR r.shortfall_open_paise <> coalesce(l.short, 0)
    """,
    # a collection = the delivery's cod_due = the order's cash due (payable, the wallet part excluded); captured
    "collection": """
        SELECT c.id::text AS ref,
               format('amount %s, cod_due %s, payable %s, %s/%s', c.amount_paise, d.cod_due_paise, o.payable_paise,
                      o.payment_method, o.payment_status) AS detail
        FROM rider_cash_ledger c
        JOIN deliveries d ON d.id = c.delivery_id
        JOIN orders o ON o.id = c.order_id
        WHERE c.kind = 'COLLECTION'
          AND (c.amount_paise <> d.cod_due_paise OR d.cod_due_paise <> o.payable_paise OR d.order_id <> o.id
               OR o.payment_method <> 'COD'
               OR o.payment_status NOT IN ('CAPTURED', 'PARTIALLY_REFUNDED', 'REFUNDED')
               OR o.captured_paise < o.wallet_applied_paise + c.amount_paise)
    """,
    # a delivered COD delivery has its collection (since RIDER_CASH_VERIFY_FROM)
    "uncollected": """
        SELECT d.id::text AS ref, format('delivered %s, cod_due %s, no collection', d.finished_at, d.cod_due_paise)
        FROM deliveries d
        WHERE d.status = 'DELIVERED' AND d.cod_due_paise > 0
          AND (CAST(:since AS timestamptz) IS NULL OR d.finished_at >= CAST(:since AS timestamptz))
          AND NOT EXISTS (SELECT 1 FROM rider_cash_ledger c WHERE c.kind = 'COLLECTION' AND c.delivery_id = d.id)
    """,
    # a deposit has exactly its drawer movement (same amount, same shift); a deposit's reversal its RIDER_CASH_REVERSAL
    "drawer": """
        SELECT l.id::text AS ref, format('%s %s, movement %s %s', l.kind, l.amount_paise, m.kind, m.amount_paise)
        FROM rider_cash_ledger l
        LEFT JOIN rider_cash_ledger o ON o.id = l.reverses_id
        LEFT JOIN pos_cash_movements m ON m.rider_cash_entry_id = l.id
        WHERE (l.kind = 'DEPOSIT'
               AND (m.id IS NULL OR m.kind <> 'RIDER_CASH_DEPOSIT' OR m.amount_paise <> -l.amount_paise
                    OR m.shift_id <> l.pos_shift_id))
           OR (l.kind = 'REVERSAL' AND o.kind = 'DEPOSIT'
               AND (m.id IS NULL OR m.kind <> 'RIDER_CASH_REVERSAL' OR m.amount_paise <> l.amount_paise))
           OR (l.kind NOT IN ('DEPOSIT', 'REVERSAL') AND m.id IS NOT NULL)
    """,
    # a reversal is the exact negative of its original
    "reversal": """
        SELECT l.id::text AS ref, format('reversal %s/%s of %s %s/%s', l.amount_paise, l.shortfall_paise, o.kind,
                                         o.amount_paise, o.shortfall_paise)
        FROM rider_cash_ledger l JOIN rider_cash_ledger o ON o.id = l.reverses_id
        WHERE l.amount_paise <> -o.amount_paise OR l.shortfall_paise <> -o.shortfall_paise OR l.rider_id <> o.rider_id
           OR o.kind NOT IN ('DEPOSIT', 'VARIANCE')
    """,
    # a rider with no cash holds no HELD collection; a DEPOSITED one names a settling entry that is not reversed
    "settlement": """
        SELECT c.id::text AS ref, format('%s, rider cash %s', c.settlement_state, r.cash_in_hand_paise)
        FROM rider_cash_ledger c JOIN riders r ON r.id = c.rider_id
        WHERE c.kind = 'COLLECTION'
          AND ((c.settlement_state = 'HELD' AND r.cash_in_hand_paise = 0)
               OR (c.settlement_state = 'DEPOSITED'
                   AND EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = c.settled_by_id)))
    """,
}


async def verify_rider_cash(session: AsyncSession, settings: Settings) -> list[CashProblem]:
    """Every check, in a READ ONLY transaction (the caller's session). Full scans: off-peak / a replica."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    since: datetime | None = settings.RIDER_CASH_VERIFY_FROM
    problems: list[CashProblem] = []
    for check, sql in CHECKS.items():
        params: dict[str, Any] = {"since": since} if ":since" in sql else {}
        for row in (await session.execute(text(sql), params)).all():
            problems.append(CashProblem(check, str(row[0]), str(row[1])))
    return problems
