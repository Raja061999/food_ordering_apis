"""
PURPOSE:    The scheduled jobs: the former cron scripts (media cleanup / reaper, coupon hold expiry, coupon counter
            verification), checkout saga recovery (5b), refunds (6a) and one retention job per pruned table. Names are
            stable: they key scheduler_runs, the per-job advisory lock and the metrics.
LAYER:      scheduler (composition)
DEPENDS ON: modules.media (cleanup, reaper), modules.coupons.maintenance, retention, scheduler.jobs/schedules
USED BY:    workers.scheduler, scripts/*.py (manual runs take the same job lock), tests

HOW TO EXTEND: append a ScheduledJob. Keep it idempotent, batched (SKIP LOCKED) and on ctx.session_factory; pick a
grace: how late a run may still be useful after a leader gap.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import time, timedelta

from app.core.config import Settings
from app.core.metrics import (
    COUPON_COUNTER_DRIFT,
    INVENTORY_UNBATCHED_DRIFT,
    RIDER_CASH_DRIFT,
    RIDER_EARNINGS_DRIFT,
    WALLET_LEDGER_DRIFT,
)
from app.core.redis import build_redis
from app.core.uow import UnitOfWork
from app.modules.catalog.overlay_verify import verify_overlays
from app.modules.checkout.recovery import resume_stuck
from app.modules.coupons.maintenance import release_expired_all, verify_counters
from app.modules.delivery.bank import build_bank
from app.modules.delivery.cash_jobs import run_cash_aging, verify_rider_cash
from app.modules.delivery.partitions import maintain_location_partitions
from app.modules.delivery.pay_jobs import sweep_pending, verify_rider_earnings
from app.modules.delivery.payout_sender import run_payout_sends
from app.modules.delivery.payouts import expire_payouts
from app.modules.delivery.photos import purge_due
from app.modules.delivery.settlement import expire_adjustments
from app.modules.inventory.expiry_watch import run_expiry_watch
from app.modules.inventory.verification import verify_inventory
from app.modules.media.cleanup import cleanup_stale_uploads
from app.modules.media.reaper import reap_processing
from app.modules.notifications.jobs import stuck_check
from app.modules.orders.outlet import auto_reject_stale
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.refunds import run_refunds
from app.modules.purchasing.digest import run_low_stock_digest
from app.modules.wallet.reconciliation import verify_ledger
from app.modules.wallet.topups import reconcile_topups
from app.retention.invariant import check_dedupe_invariant
from app.retention.policies import RetentionPolicy, policies
from app.retention.pruner import prune
from app.scheduler.jobs import JobContext, JobResult, ScheduledJob
from app.scheduler.schedules import DailyAt, Every

MIN = timedelta(minutes=1)


async def _cleanup_uploads(ctx: JobContext) -> JobResult:
    if ctx.storage is None:
        raise RuntimeError("media.cleanup_uploads needs object storage")
    async with UnitOfWork(ctx.session_factory) as uow:
        report = await cleanup_stale_uploads(uow, ctx.storage, ctx.settings)
    return asdict(report)


async def _reap_processing(ctx: JobContext) -> JobResult:
    async with UnitOfWork(ctx.session_factory) as uow:
        report = await reap_processing(uow, ctx.settings)
    return asdict(report)


async def _release_expired_coupons(ctx: JobContext) -> JobResult:
    return {"released": await release_expired_all(ctx.session_factory, ctx.settings)}


async def _verify_coupon_counters(ctx: JobContext) -> JobResult:
    # Report-only on schedule (repairs stay a human decision: scripts/verify_coupon_counters.py --fix).
    drift = await verify_counters(ctx.session_factory, ctx.settings, fix=False)
    COUPON_COUNTER_DRIFT.set(len(drift))
    return {"coupons_with_drift": len(drift), "codes": [d.code for d in drift[:20]]}


async def _resume_sagas(ctx: JobContext) -> JobResult:
    return asdict(await resume_stuck(ctx.session_factory, ctx.settings))


async def _refunds(ctx: JobContext) -> JobResult:
    # A per-run gateway (the mock owns a pool; Razorpay an HTTP client): closed when the run ends.
    gateway = build_gateway(ctx.settings)
    try:
        run = await run_refunds(ctx.session_factory, ctx.settings, gateway)
    finally:
        await gateway.aclose()
    return asdict(run)


async def _auto_reject(ctx: JobContext) -> JobResult:
    run = await auto_reject_stale(ctx.session_factory, ctx.settings)
    return {"rejected": run.rejected, "skipped": run.skipped, "order_ids": run.order_ids[:20]}


async def _reconcile_topups(ctx: JobContext) -> JobResult:
    gateway = build_gateway(ctx.settings)  # per run (the mock owns a pool), closed when the run ends
    try:
        return await reconcile_topups(ctx.session_factory, ctx.settings, gateway)
    finally:
        await gateway.aclose()


async def _verify_ledger(ctx: JobContext) -> JobResult:
    # Report-only (a ledger repair is a human decision; entries are append-only anyway).
    async with ctx.session_factory() as session:
        problems = await verify_ledger(session)
    WALLET_LEDGER_DRIFT.set(len(problems))
    return {"problems": len(problems), "checks": sorted({p.check for p in problems})}


async def _expiry_watch(ctx: JobContext) -> JobResult:
    return asdict(await run_expiry_watch(ctx.session_factory, ctx.settings, still_leader=ctx.still_leader))


async def _low_stock_digest(ctx: JobContext) -> JobResult:
    return asdict(await run_low_stock_digest(ctx.session_factory, ctx.settings, still_leader=ctx.still_leader))


async def _verify_inventory(ctx: JobContext) -> JobResult:
    # Report-only (a stock correction is a human decision: a count or an adjustment).
    async with ctx.session_factory() as session:
        problems = await verify_inventory(session)
    INVENTORY_UNBATCHED_DRIFT.set(sum(1 for p in problems if p.check == "unbatched"))
    return {"problems": len(problems), "checks": sorted({p.check for p in problems})}


async def _overlay_verify(ctx: JobContext) -> JobResult:
    # 8c-3b: cached menu overlay == a fresh compute for every outlet (read-only; gauge overlay_drift + alert)
    redis = build_redis(ctx.settings)
    try:
        run = await verify_overlays(ctx.session_factory, redis, ctx.settings)
    finally:
        await redis.aclose()
    return {"outlets": run.outlets, "cached": run.cached, "drift": len(run.drift), "redis_down": run.redis_down}


async def _location_partitions(ctx: JobContext) -> JobResult:
    # 9b-1: rider_locations months ahead / past retention (the SQL functions of migration 0044)
    return asdict(await maintain_location_partitions(ctx.session_factory, ctx.settings))


async def _cash_aging(ctx: JobContext) -> JobResult:
    # 9c-1: riders holding COD cash too long -> one capped alert per outlet, once per holding; gauges for alerting
    return asdict(await run_cash_aging(ctx.session_factory, ctx.settings))


async def _cash_verify(ctx: JobContext) -> JobResult:
    # 9c-1: report-only recount of rider cash (a correction is a human decision: a reversal or a 9c-2 adjustment)
    async with ctx.session_factory() as session, session.begin():
        problems = await verify_rider_cash(session, ctx.settings)
    RIDER_CASH_DRIFT.set(len(problems))
    return {"problems": len(problems), "checks": sorted({p.check for p in problems})}


async def _earnings_verify(ctx: JobContext) -> JobResult:
    # 9c-2a: report-only recount of rider pay (a correction is a maker-checker adjustment)
    async with ctx.session_factory() as session, session.begin():
        problems = await verify_rider_earnings(session, ctx.settings)
    RIDER_EARNINGS_DRIFT.set(len(problems))
    return {"problems": len(problems), "checks": sorted({p.check for p in problems})}


async def _earnings_pending(ctx: JobContext) -> JobResult:
    # 9c-2a: deliveries that waited for a rate card, priced once a card covers them (idempotent); gauges for alerting
    run = await sweep_pending(ctx.session_factory, ctx.settings)
    return {"outlets": run.outlets, "priced": run.priced, "waiting": run.waiting, "oldest_s": run.oldest_s}


async def _adjustments_expire(ctx: JobContext) -> JobResult:
    # 9c-2a: undecided rider adjustments past expires_at -> EXPIRED (nothing moves)
    async with UnitOfWork(ctx.session_factory) as uow:
        expired = await expire_adjustments(uow)
    return {"expired": expired}


async def _payouts_send(ctx: JobContext) -> JobResult:
    # 9c-2b-2: a per-run bank (the simulated bank owns a pool): closed when the run ends
    bank = build_bank(ctx.settings)
    try:
        run = await run_payout_sends(ctx.session_factory, ctx.settings, bank)
    finally:
        await bank.aclose()
    return asdict(run)


async def _photos_purge(ctx: JobContext) -> JobResult:
    # 9c-3: delivery photos past retention (or never linked to a delivery) lose their objects and become PURGED
    if ctx.storage is None:
        raise RuntimeError("delivery.photos_purge needs object storage")
    return await purge_due(ctx.session_factory, ctx.storage, ctx.settings)


async def _notifications_stuck(ctx: JobContext) -> JobResult:
    # 10a-1: deliveries QUEUED / SENDING too long, per channel -> gauge notification_deliveries_stuck (read-only)
    return await stuck_check(ctx.session_factory, ctx.settings.NOTIFICATION_STUCK_MINUTES)


async def _payouts_expire(ctx: JobContext) -> JobResult:
    # 9c-2b-1: payout drafts nobody approved before expires_at -> EXPIRED, every line's money given back
    expired, paise = await expire_payouts(ctx.session_factory)
    return {"expired": expired, "given_back_paise": paise}


async def _dedupe_invariant(ctx: JobContext) -> JobResult:
    # Keeps retention_dedupe_invariant_ok fresh between prune runs (alert source); raises nothing, prunes nothing.
    verdict = await check_dedupe_invariant(ctx.settings)
    return {"ok": verdict.ok, "detail": verdict.describe()}


def retention_job_name(policy: RetentionPolicy) -> str:
    return f"retention.{policy.table}"


def _retention_job(policy: RetentionPolicy, settings: Settings) -> ScheduledJob:
    async def run(ctx: JobContext) -> JobResult:
        return await prune(policy, ctx)

    return ScheduledJob(
        name=retention_job_name(policy),
        schedule=Every(timedelta(hours=1)),
        run=run,
        timeout_s=settings.RETENTION_MAX_RUNTIME_S + 60,
        grace_s=30 * 60,
        statement_timeout_ms=settings.RETENTION_BATCH_STATEMENT_TIMEOUT_MS,
        lock_timeout_ms=1000,
        description=f"prune {policy.table} (retention {policy.retention(settings)})",
    )


def build_jobs(settings: Settings) -> list[ScheduledJob]:
    """Every scheduled job (the scheduler registry)."""
    return [
        ScheduledJob(
            name="media.cleanup_uploads",
            schedule=Every(15 * MIN),
            run=_cleanup_uploads,
            timeout_s=600,
            grace_s=5 * 60,
            description="expire stale INITIATED uploads, abort orphan multipart uploads",
        ),
        ScheduledJob(
            name="media.reap_processing",
            schedule=Every(5 * MIN),
            run=_reap_processing,
            timeout_s=120,
            grace_s=2 * 60,
            description="re-queue / fail uploads stuck in PROCESSING",
        ),
        ScheduledJob(
            name="coupons.release_expired",
            schedule=Every(5 * MIN),
            run=_release_expired_coupons,
            timeout_s=120,
            grace_s=2 * 60,
            description="release expired coupon reservations",
        ),
        ScheduledJob(
            name="coupons.verify_counters",
            schedule=DailyAt(time(3, 30)),
            run=_verify_coupon_counters,
            timeout_s=1800,
            grace_s=2 * 3600,
            statement_timeout_ms=600_000,  # a full recount of coupon_redemptions, off-peak
            description="recount coupon counters, report drift (coupon_counter_drift)",
        ),
        ScheduledJob(
            name="checkout.resume_sagas",
            schedule=Every(MIN),
            run=_resume_sagas,
            timeout_s=120,
            grace_s=60,
            description="finish or compensate checkout sagas stuck mid-step (crashed / timed-out requests)",
        ),
        ScheduledJob(
            name="payments.refunds",
            schedule=Every(MIN),
            run=_refunds,
            timeout_s=120,
            grace_s=60,
            description="plan refunds for orders that owe money (and late captures), issue them, settle answers",
        ),
        ScheduledJob(
            name="orders.auto_reject",
            schedule=Every(MIN),
            run=_auto_reject,
            timeout_s=120,
            grace_s=60,
            description="PENDING orders nobody accepted within ORDER_ACCEPT_TIMEOUT_S -> REJECTED (refund job pays)",
        ),
        ScheduledJob(
            name="wallet.reconcile_topups",
            schedule=Every(5 * MIN),
            run=_reconcile_topups,
            timeout_s=120,
            grace_s=5 * 60,
            description="pending wallet top-ups past their deadline: ask the provider, credit or expire",
        ),
        ScheduledJob(
            name="wallet.verify_ledger",
            schedule=DailyAt(time(3, 45)),
            run=_verify_ledger,
            timeout_s=1800,
            grace_s=2 * 3600,
            statement_timeout_ms=600_000,  # full scans of ledger_lines, off-peak
            description="verify the wallet ledger (balances = lines, balanced entries, total 0): wallet_ledger_drift",
        ),
        ScheduledJob(
            name="ops.dedupe_invariant",
            schedule=Every(10 * MIN),
            run=_dedupe_invariant,
            timeout_s=60,
            grace_s=10 * 60,
            description="read the broker's real topic lifetimes vs DEDUPE_RETENTION_DAYS (gauge for alerting)",
        ),
        ScheduledJob(
            name="inventory.expiry_watch",
            schedule=Every(timedelta(hours=1)),
            run=_expiry_watch,
            timeout_s=settings.INVENTORY_JOB_MAX_RUNTIME_S + 60,
            grace_s=30 * 60,  # a missed hour is caught up by the next run anyway (stages are state, not slots)
            statement_timeout_ms=15_000,
            lock_timeout_ms=1_000,  # SKIP LOCKED never waits; this bounds anything else
            description="batches near / past their use-by date: one BatchesExpiring alert per stage (alert-only)",
        ),
        ScheduledJob(
            name="inventory.low_stock_digest",
            schedule=Every(timedelta(hours=1)),
            run=_low_stock_digest,
            timeout_s=settings.INVENTORY_JOB_MAX_RUNTIME_S + 60,
            grace_s=30 * 60,
            statement_timeout_ms=15_000,
            lock_timeout_ms=1_000,
            description="one LowStockDigest per outlet-local day at/after INVENTORY_DIGEST_LOCAL_HOUR",
        ),
        ScheduledJob(
            name="delivery.location_partitions",
            schedule=Every(timedelta(hours=6)),
            run=_location_partitions,
            timeout_s=300,
            grace_s=6 * 3600,  # a missed run is the next one (state, not slots); the gauge alerts long before a gap
            statement_timeout_ms=60_000,
            lock_timeout_ms=2_000,  # ATTACH / DETACH need the parent briefly: fail fast, retry on the next run
            description="9b-1: rider_locations month partitions ahead / dropped past RIDER_LOCATION_RETENTION_DAYS",
        ),
        ScheduledJob(
            name="delivery.cash_aging",
            schedule=Every(timedelta(hours=1)),
            run=_cash_aging,
            timeout_s=120,
            grace_s=30 * 60,  # a missed hour is the next run (the flag is state, not a slot)
            statement_timeout_ms=15_000,
            lock_timeout_ms=1_000,  # SKIP LOCKED never waits; this bounds anything else
            description="9c-1: riders holding COD cash > RIDER_CASH_MAX_HOLD_HOURS: one capped alert per outlet",
        ),
        ScheduledJob(
            name="delivery.cash_verify",
            schedule=DailyAt(time(4, 15)),
            run=_cash_verify,
            timeout_s=1800,
            grace_s=2 * 3600,
            statement_timeout_ms=600_000,  # full scans of rider_cash_ledger, off-peak
            description="9c-1: recount rider cash balances / links from the ledger (gauge rider_cash_drift; read-only)",
        ),
        ScheduledJob(
            name="delivery.earnings_verify",
            schedule=DailyAt(time(4, 30)),
            run=_earnings_verify,
            timeout_s=1800,
            grace_s=2 * 3600,
            statement_timeout_ms=600_000,  # full scans of rider_earnings_ledger, off-peak
            description="9c-2a: recount rider earnings / deductions / adjustments and re-price every earning "
            "(gauge rider_earnings_drift; read-only)",
        ),
        ScheduledJob(
            name="delivery.earnings_pending",
            schedule=Every(10 * MIN),
            run=_earnings_pending,
            timeout_s=300,
            grace_s=30 * 60,  # a missed run is the next one (the rows wait; nothing is lost)
            statement_timeout_ms=30_000,
            lock_timeout_ms=5_000,  # an outlet's card lock is held only for one publish / one pricing transaction
            description="9c-2a: price deliveries that waited for a rate card once a card covers them "
            "(gauges rider_earnings_pending / _oldest_seconds)",
        ),
        ScheduledJob(
            name="delivery.adjustments_expire",
            schedule=Every(timedelta(hours=1)),
            run=_adjustments_expire,
            timeout_s=60,
            grace_s=2 * 3600,
            statement_timeout_ms=10_000,
            lock_timeout_ms=1_000,  # SKIP LOCKED never waits; this bounds anything else
            description="9c-2a: rider adjustments undecided past expires_at -> EXPIRED",
        ),
        ScheduledJob(
            name="delivery.payouts_expire",
            schedule=Every(timedelta(hours=1)),
            run=_payouts_expire,
            timeout_s=300,
            grace_s=2 * 3600,
            statement_timeout_ms=30_000,
            lock_timeout_ms=5_000,  # the batch row: SKIP LOCKED; the riders: held only by short pay transactions
            description="9c-2b-1: rider payout drafts unapproved past expires_at -> EXPIRED (the money goes back to "
            "the riders' balances)",
        ),
        ScheduledJob(
            name="delivery.photos_purge",
            schedule=Every(60 * MIN),
            run=_photos_purge,
            timeout_s=600,
            grace_s=60 * 60,  # a missed run is the next one (retention is in days)
            statement_timeout_ms=15_000,
            lock_timeout_ms=5_000,  # the due uploads: SKIP LOCKED
            description="9c-3: delivery photos DELIVERY_PHOTO_RETENTION_DAYS after their delivery finished (or never "
            "linked after DELIVERY_PHOTO_ORPHAN_HOURS): original + derivatives deleted, the upload PURGED",
        ),
        ScheduledJob(
            name="notifications.stuck_check",
            schedule=Every(5 * MIN),
            run=_notifications_stuck,
            timeout_s=60,
            grace_s=10 * 60,  # a missed run is simply the next one (a check)
            statement_timeout_ms=10_000,
            lock_timeout_ms=1_000,
            description="10a-1: notification deliveries QUEUED / SENDING for over NOTIFICATION_STUCK_MINUTES, per "
            "channel (gauge notification_deliveries_stuck; read-only: Kafka redelivers, the DLQ replays)",
        ),
        ScheduledJob(
            name="delivery.payouts_send",
            schedule=Every(5 * MIN),
            run=_payouts_send,
            timeout_s=240,  # > RIDER_PAYOUT_SEND_BUDGET_S (max 240): the run stops claiming at its budget
            grace_s=10 * 60,  # a missed run is simply the next one
            statement_timeout_ms=15_000,
            lock_timeout_ms=5_000,  # claims SKIP LOCKED; a settle waits only for another settle of the batch
            description="9c-2b-2: rider payout lines not sent yet (or SENDING with no answer: asked with the same "
            "key) sent to the bank; gauge rider_payout_lines_stuck",
        ),
        ScheduledJob(
            name="menu.overlay_verify",
            schedule=Every(5 * MIN),
            run=_overlay_verify,
            timeout_s=120,
            grace_s=10 * 60,  # a missed run is simply the next one (a check, not a slot)
            statement_timeout_ms=15_000,
            lock_timeout_ms=1_000,
            description="8c-3b: cached menu overlay vs a fresh compute per outlet (gauge overlay_drift; read-only)",
        ),
        ScheduledJob(
            name="inventory.verify",
            schedule=DailyAt(time(4, 0)),
            run=_verify_inventory,
            timeout_s=1800,
            grace_s=2 * 3600,
            statement_timeout_ms=600_000,  # grouped full scans of batches / hold lines, off-peak
            description="on_hand = batches, reserved = held hold lines: inventory_unbatched_drift_items",
        ),
        *(_retention_job(policy, settings) for policy in policies()),
    ]


def job_named(settings: Settings, name: str) -> ScheduledJob:
    for job in build_jobs(settings):
        if job.name == name:
            return job
    raise KeyError(name)
