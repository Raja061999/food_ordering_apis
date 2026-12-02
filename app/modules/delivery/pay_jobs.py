"""
PURPOSE:    The rider pay batch jobs (9c-2a, ADR 0044; 9c-2b-1 payouts, ADR 0045):
              - `delivery.earnings_verify` (daily) + scripts/verify_rider_earnings.py: a READ-ONLY recount: the stored
                earnings balance = the ledger's sum, the pay period's totals = the sums of the rows stamped with the
                rider's CURRENT period, the period number = 1 + the rider's PAYOUT rows (9c-2b-1: every payout line
                closes exactly one period), every payout line = exactly one PAYOUT of -amount (+ one PAYOUT_REVERSAL
                of +amount when REVERSED or, 9c-2b-2, FAILED) of the line's rider, its status one its batch's allows,
                every batch's totals = its lines' sums (9c-2b-2: and its paid / failed counts and sums; an APPROVED
                batch still has an open line), every EARNING = its recomputed price from the
                card in force at the delivery's finished_at and the delivery's stored facts, every DEDUCTION = its
                cash RESOLUTION, no variance resolved past its shortfall, every approved adjustment = exactly one
                ledger row of its amount (and no row for any other), no finished delivery with neither an EARNING nor
                a pending row (since RIDER_EARNINGS_VERIFY_FROM, older than RIDER_EARNINGS_LAG_MINUTES), and no
                pending row that is paid already or that a card now covers past the lag. Gauge rider_earnings_drift;
              - `delivery.earnings_pending` (every 10 min): price the deliveries a card now covers, outlet by outlet
                (each under its EXCLUSIVE rate-card lock, its own transaction); gauges rider_earnings_pending /
                rider_earnings_pending_oldest_seconds;
              - `delivery.adjustments_expire` (hourly): undecided requests past expires_at -> EXPIRED;
              - `delivery.payouts_expire` (hourly, 9c-2b-1): payout drafts past expires_at -> EXPIRED, every line's
                money given back (payouts.expire_payouts).
LAYER:      modules / delivery (batch jobs)
DEPENDS ON: core.config, core.uow, delivery.earnings (price_pending, lock_rate_cards), delivery.settlement
USED BY:    scheduler.registry, scripts/verify_rider_earnings.py, tests

The "price" check mirrors earnings.DistanceRateCard in SQL (integer division of non-negative integers = floor, so
(2n + d) / (2d) is the same half-up rounding): a change of the rule changes this check too (the unit test pins both
against each other).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.rider_pay import BATCH_LINE_STATUS, GIVEN_BACK_LINE_STATUSES, PENDING_BATCH_MAX
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import RIDER_EARNINGS_PENDING, RIDER_EARNINGS_PENDING_OLDEST_SECONDS
from app.core.uow import UnitOfWork
from app.modules.delivery.cash_jobs import CashProblem
from app.modules.delivery.earnings import lock_rate_cards, price_pending

log = get_logger()

PRICE_SQL = """
CASE WHEN d.status = 'FAILED' THEN CASE WHEN d.attempt_proven THEN c.failed_attempt_paise ELSE 0 END
     ELSE c.base_paise + (2 * greatest(0, (2 * d.straight_m::bigint * c.road_factor_bp + 10000) / 20000
                                          - c.included_m) * c.per_km_paise + 1000) / 2000
END
"""

CHECKS: dict[str, str] = {
    # the stored balance = the ledger's sum; the period's totals = the rows stamped with the CURRENT period; the
    # period number = 1 + the PAYOUT rows (each payout line closes one period); no row from a future period
    "balance": """
        SELECT r.id::text AS ref,
               format('balance %s != ledger %s, earned %s != %s, deducted %s != %s, period %s != 1 + %s payouts'
                      ' (latest row %s)', r.earnings_balance_paise, l.total, r.earned_period_paise, l.earned,
                      r.deducted_period_paise, l.deducted, r.pay_period, l.payouts, l.latest) AS detail
        FROM riders r
        CROSS JOIN LATERAL (
            SELECT coalesce(sum(e.amount_paise), 0) AS total,
                   coalesce(sum(e.amount_paise) FILTER (WHERE e.kind = 'EARNING' AND e.pay_period = r.pay_period), 0)
                       AS earned,
                   coalesce(-sum(e.amount_paise) FILTER (WHERE e.kind = 'DEDUCTION' AND e.pay_period = r.pay_period),
                            0) AS deducted,
                   count(*) FILTER (WHERE e.kind = 'PAYOUT') AS payouts,
                   coalesce(max(e.pay_period), 1) AS latest
            FROM rider_earnings_ledger e WHERE e.rider_id = r.id) l
        WHERE r.earnings_balance_paise <> l.total OR r.earned_period_paise <> l.earned
           OR r.deducted_period_paise <> l.deducted OR r.pay_period <> 1 + l.payouts OR l.latest > r.pay_period
    """,
    # 9c-2b-1: a payout line took its amount once (a PAYOUT of -amount, same rider) and gave it back once exactly
    # when REVERSED (9c-2b-2: or FAILED); its status is one its batch's status allows (BATCH_LINE_STATUS)
    "payout_line": """
        SELECT pl.id::text AS ref,
               format('%s line of %s in a %s batch: payout rows %s (%s), reversal rows %s (%s), same rider %s',
                      pl.status, pl.amount_paise, b.status, x.np, x.sp, x.nr, x.sr, x.same_rider) AS detail
        FROM rider_payout_lines pl
        JOIN rider_payout_batches b ON b.id = pl.batch_id
        CROSS JOIN LATERAL (
            SELECT count(*) FILTER (WHERE e.kind = 'PAYOUT') AS np,
                   coalesce(sum(e.amount_paise) FILTER (WHERE e.kind = 'PAYOUT'), 0) AS sp,
                   count(*) FILTER (WHERE e.kind = 'PAYOUT_REVERSAL') AS nr,
                   coalesce(sum(e.amount_paise) FILTER (WHERE e.kind = 'PAYOUT_REVERSAL'), 0) AS sr,
                   coalesce(bool_and(e.rider_id = pl.rider_id), true) AS same_rider
            FROM rider_earnings_ledger e WHERE e.payout_line_id = pl.id) x
        WHERE x.np <> 1 OR x.sp <> -pl.amount_paise OR NOT x.same_rider
           OR x.nr <> (CASE WHEN pl.status IN (@GIVEN_BACK@) THEN 1 ELSE 0 END) OR x.sr <> (CASE WHEN x.nr = 1
              THEN pl.amount_paise ELSE 0 END)
           OR (pl.status = ANY(@LINE_STATUS_CASE@)) IS NOT TRUE
    """,
    # 9c-2b-1: a batch's totals are its lines' sums, and a batch has at least one line. 9c-2b-2: its paid / failed
    # counts and sums are its PAID / FAILED lines', and an APPROVED batch still has a line the bank has not answered
    # for (the last answer completes it in the same transaction)
    "payout_batch": """
        SELECT b.id::text AS ref,
               format('%s batch: total %s != lines %s, count %s != %s, paid %s/%s != %s/%s, failed %s/%s != %s/%s,'
                      ' open lines %s', b.status, b.total_paise, coalesce(s.total, 0), b.line_count, coalesce(s.n, 0),
                      b.paid_count, b.paid_paise, coalesce(s.np, 0), coalesce(s.sp, 0), b.failed_count,
                      b.failed_paise, coalesce(s.nf, 0), coalesce(s.sf, 0), coalesce(s.open, 0)) AS detail
        FROM rider_payout_batches b
        LEFT JOIN (SELECT batch_id, sum(amount_paise) AS total, count(*) AS n,
                          count(*) FILTER (WHERE status = 'PAID') AS np,
                          coalesce(sum(amount_paise) FILTER (WHERE status = 'PAID'), 0) AS sp,
                          count(*) FILTER (WHERE status = 'FAILED') AS nf,
                          coalesce(sum(amount_paise) FILTER (WHERE status = 'FAILED'), 0) AS sf,
                          count(*) FILTER (WHERE status IN ('APPROVED', 'SENDING')) AS open
                   FROM rider_payout_lines GROUP BY batch_id) s ON s.batch_id = b.id
        WHERE b.total_paise <> coalesce(s.total, 0) OR b.line_count <> coalesce(s.n, 0) OR coalesce(s.n, 0) = 0
           OR b.paid_count <> coalesce(s.np, 0) OR b.paid_paise <> coalesce(s.sp, 0)
           OR b.failed_count <> coalesce(s.nf, 0) OR b.failed_paise <> coalesce(s.sf, 0)
           OR (b.status = 'APPROVED' AND coalesce(s.open, 0) = 0)
    """,
    # an EARNING = the price recomputed from its card and the DELIVERY's stored facts; the card was the delivery
    # outlet's card in force at its finished_at; the row's distance is the delivery's; finished, ridden by this rider
    "price": """
        SELECT e.id::text AS ref,
               format('%s %s/%s paid %s, card %s (in force: %s), expected %s', d.status, e.straight_m, d.straight_m,
                      e.amount_paise, e.rate_card_id, f.id, @PRICE@) AS detail
        FROM rider_earnings_ledger e
        JOIN deliveries d ON d.id = e.delivery_id
        JOIN rider_rate_cards c ON c.id = e.rate_card_id
        LEFT JOIN LATERAL (SELECT k.id FROM rider_rate_cards k
                           WHERE k.outlet_id = d.outlet_id AND k.effective_from <= d.finished_at
                           ORDER BY k.effective_from DESC LIMIT 1) f ON true
        WHERE e.kind = 'EARNING'
          AND (d.status NOT IN ('DELIVERED', 'FAILED') OR d.rider_id IS DISTINCT FROM e.rider_id
               OR e.rate_card_id IS DISTINCT FROM f.id
               OR e.straight_m IS DISTINCT FROM d.straight_m
               OR e.amount_paise <> @PRICE@)
    """,
    # a DEDUCTION = its DEDUCT resolution's shortfall effect (same rider); every DEDUCT has exactly its DEDUCTION
    "deduction": """
        SELECT coalesce(e.id, x.id)::text AS ref,
               format('deduction %s, resolution %s %s %s', e.amount_paise, x.kind, x.resolution, x.shortfall_paise)
        FROM rider_earnings_ledger e
        FULL JOIN (SELECT * FROM rider_cash_ledger WHERE kind = 'RESOLUTION' AND resolution = 'DEDUCT') x
               ON x.id = e.cash_entry_id
        WHERE (e.id IS NOT NULL AND e.kind = 'DEDUCTION'
               AND (x.id IS NULL OR e.amount_paise <> x.shortfall_paise OR e.rider_id <> x.rider_id))
           OR (e.id IS NULL AND x.id IS NOT NULL)
    """,
    # resolutions never exceed their variance's shortfall; an overage is confirmed at most once; never reversed
    "resolution": """
        SELECT v.id::text AS ref,
               format('variance %s shortfall %s, resolved %s in %s decision(s)', v.amount_paise, v.shortfall_paise,
                      -sum(r.shortfall_paise), count(*)) AS detail
        FROM rider_cash_ledger v JOIN rider_cash_ledger r ON r.related_id = v.id AND r.kind = 'RESOLUTION'
        WHERE v.kind = 'VARIANCE'
        GROUP BY v.id
        HAVING v.shortfall_paise + sum(r.shortfall_paise) < 0 OR (v.amount_paise > 0 AND count(*) > 1)
            OR bool_or(EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = v.id))
    """,
    # an APPROVED adjustment has exactly one row, in its target's ledger, of its amount; any other status has none
    "adjustment": """
        SELECT a.id::text AS ref, format('%s %s %s: cash rows %s, earnings rows %s', a.status, a.target,
                                         a.amount_paise, coalesce(c.n, 0), coalesce(e.n, 0)) AS detail
        FROM rider_adjustments a
        LEFT JOIN (SELECT adjustment_id, count(*) AS n, sum(amount_paise) AS amt FROM rider_cash_ledger
                   WHERE adjustment_id IS NOT NULL GROUP BY adjustment_id) c ON c.adjustment_id = a.id
        LEFT JOIN (SELECT adjustment_id, count(*) AS n, sum(amount_paise) AS amt FROM rider_earnings_ledger
                   WHERE adjustment_id IS NOT NULL GROUP BY adjustment_id) e ON e.adjustment_id = a.id
        WHERE (a.status = 'APPROVED' AND NOT (
                  (a.target = 'CASH' AND c.n = 1 AND c.amt = a.amount_paise AND e.n IS NULL)
               OR (a.target = 'EARNINGS' AND e.n = 1 AND e.amt = a.amount_paise AND c.n IS NULL)))
           OR (a.status <> 'APPROVED' AND (c.n IS NOT NULL OR e.n IS NOT NULL))
    """,
    # a finished, ridden 9c-2a delivery has its EARNING or waits for a card (since RIDER_EARNINGS_VERIFY_FROM; the
    # consumer's lag excluded; straight_m NULL = finished before 0046: never paid by this path)
    "unrecorded": """
        SELECT d.id::text AS ref, format('%s at %s, no earning and not pending', d.status, d.finished_at)
        FROM deliveries d
        WHERE d.status IN ('DELIVERED', 'FAILED') AND d.rider_id IS NOT NULL AND d.straight_m IS NOT NULL
          AND d.finished_at < now() - make_interval(mins => :lag)
          AND (CAST(:since AS timestamptz) IS NULL OR d.finished_at >= CAST(:since AS timestamptz))
          AND NOT EXISTS (SELECT 1 FROM rider_earnings_ledger e WHERE e.kind = 'EARNING' AND e.delivery_id = d.id)
          AND NOT EXISTS (SELECT 1 FROM rider_earnings_pending p WHERE p.delivery_id = d.id)
    """,
    # a pending row is never also paid, and is never left waiting past the lag once a card covers it
    "pending": """
        SELECT p.delivery_id::text AS ref,
               format('pending since %s: %s', p.created_at,
                      CASE WHEN EXISTS (SELECT 1 FROM rider_earnings_ledger e
                                        WHERE e.kind = 'EARNING' AND e.delivery_id = p.delivery_id)
                           THEN 'already paid' ELSE 'a card covers it' END) AS detail
        FROM rider_earnings_pending p
        WHERE EXISTS (SELECT 1 FROM rider_earnings_ledger e WHERE e.kind = 'EARNING' AND e.delivery_id = p.delivery_id)
           OR (p.created_at < now() - make_interval(mins => :lag)
               AND EXISTS (SELECT 1 FROM rider_rate_cards k
                           WHERE k.outlet_id = p.outlet_id AND k.effective_from <= p.finished_at))
    """,
}

CHECKS["price"] = CHECKS["price"].replace("@PRICE@", PRICE_SQL)  # one formula, written once (a constant)


def _quoted(values: Any) -> str:
    return ", ".join(f"'{v.value}'" for v in sorted(values))


def line_status_case() -> str:
    """BATCH_LINE_STATUS in SQL: the line statuses a batch's status allows (one map, written once)."""
    whens = " ".join(
        f"WHEN '{batch.value}' THEN ARRAY[{_quoted(lines)}]::text[]" for batch, lines in BATCH_LINE_STATUS.items()
    )
    return f"CASE b.status {whens} END"


CHECKS["payout_line"] = (
    CHECKS["payout_line"]
    .replace("@LINE_STATUS_CASE@", line_status_case())
    .replace("@GIVEN_BACK@", _quoted(GIVEN_BACK_LINE_STATUSES))
)


async def verify_rider_earnings(session: AsyncSession, settings: Settings) -> list[CashProblem]:
    """Every check, in a READ ONLY transaction (the caller's session). Full scans: off-peak / a replica."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    since: datetime | None = settings.RIDER_EARNINGS_VERIFY_FROM
    problems: list[CashProblem] = []
    for check, sql in CHECKS.items():
        params: dict[str, Any] = {}
        if ":lag" in sql:
            params["lag"] = settings.RIDER_EARNINGS_LAG_MINUTES
        if ":since" in sql:
            params["since"] = since
        for row in (await session.execute(text(sql), params)).all():
            problems.append(CashProblem(check, str(row[0]), str(row[1])))
    return problems


# ---------------------------------------------------------------------------------------------- pending sweep
PENDING_OUTLETS = text("""
SELECT DISTINCT p.outlet_id FROM rider_earnings_pending p
WHERE EXISTS (SELECT 1 FROM rider_rate_cards k WHERE k.outlet_id = p.outlet_id AND k.effective_from <= p.finished_at)
""")
PENDING_GAUGES = text("""
SELECT count(*) AS n, coalesce(extract(epoch FROM now() - min(created_at)), 0) AS oldest_s FROM rider_earnings_pending
""")


@dataclass
class PendingSweep:
    outlets: int = 0
    priced: int = 0
    waiting: int = 0
    oldest_s: int = 0
    priced_by_outlet: dict[str, int] = field(default_factory=dict)


async def sweep_pending(factory: async_sessionmaker[AsyncSession], settings: Settings) -> PendingSweep:
    """
    Every outlet with a waiting delivery that a card now covers: price up to PENDING_BATCH_MAX of them in ONE
    transaction per outlet, under that outlet's EXCLUSIVE rate-card lock (the same lock a publish takes, so a sweep
    and a publish never price the same delivery from two different views of the cards). Idempotent. Then the gauges.
    """
    run = PendingSweep()
    async with factory() as session:
        outlets = [r.outlet_id for r in (await session.execute(PENDING_OUTLETS)).all()]
    for outlet_id in outlets:
        async with UnitOfWork(factory) as uow:
            await lock_rate_cards(uow.session, outlet_id, exclusive=True)
            priced = await price_pending(uow, outlet_id, PENDING_BATCH_MAX)
            await uow.commit()
        run.priced += priced
        run.priced_by_outlet[str(outlet_id)] = priced
    run.outlets = len(outlets)
    async with factory() as session:
        g = (await session.execute(PENDING_GAUGES)).one()
    run.waiting, run.oldest_s = int(g.n), int(g.oldest_s)
    RIDER_EARNINGS_PENDING.set(run.waiting)
    RIDER_EARNINGS_PENDING_OLDEST_SECONDS.set(run.oldest_s)
    if run.waiting:
        log.warning("delivery.earnings_waiting_for_card", waiting=run.waiting, oldest_s=run.oldest_s)
    return run
