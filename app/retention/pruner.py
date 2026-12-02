"""
PURPOSE:    Run one retention policy: guard (dedupe invariant from the broker), compute the cutoff on the DB clock,
            then batches of ~RETENTION_BATCH_SIZE rows, each in its own short transaction (SET LOCAL statement_timeout
            / lock_timeout from the job's session factory), a pause between batches, a max runtime per run, and a
            leadership check before every batch.
LAYER:      retention (application)
DEPENDS ON: retention.policies, retention.invariant, scheduler.jobs (JobContext), core.metrics
USED BY:    scheduler.registry (one job per table), scripts/prune.py (manual, --dry-run)

A run that stops early (max runtime, leadership lost) is fine: every batch committed on its own, the next run
continues from the remaining rows.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy import text

from app.core.logging import get_logger
from app.core.metrics import RETENTION_REFUSED, RETENTION_ROWS_PRUNED
from app.retention.invariant import InvariantResult, check_dedupe_invariant
from app.retention.policies import RetentionPolicy
from app.scheduler.jobs import JobContext, JobResult

log = get_logger()

InvariantCheck = Callable[[], Awaitable[InvariantResult]]
INVARIANT_KEY = "dedupe_invariant"  # JobContext.extras key: an injected checker (tests); default = the broker


class RetentionRefusedError(RuntimeError):
    """The dedupe invariant does not hold (or cannot be verified): nothing was deleted."""


async def _cutoff(ctx: JobContext, policy: RetentionPolicy) -> datetime:
    async with ctx.session_factory() as session:
        value = await session.scalar(
            text("SELECT clock_timestamp() - make_interval(secs => :s)"),
            {"s": policy.retention(ctx.settings).total_seconds()},
        )
    assert value is not None  # noqa: S101
    return value  # type: ignore[no-any-return]


async def prune(policy: RetentionPolicy, ctx: JobContext) -> JobResult:
    """
    Prune (or with ctx.dry_run, count) one table's expired rows.

    Raises:
        RetentionRefusedError: a guarded table and the dedupe invariant fails (or Kafka cannot be asked).
    """
    settings = ctx.settings
    if policy.guarded:
        check: InvariantCheck = ctx.extras.get(INVARIANT_KEY) or (lambda: check_dedupe_invariant(settings))
        verdict = await check()
        if not verdict.ok:
            RETENTION_REFUSED.labels(table=policy.table, reason=verdict.reason).inc()
            raise RetentionRefusedError(f"{policy.table}: {verdict.describe()}")
    cutoff = await _cutoff(ctx, policy)
    deadline = time.monotonic() + settings.RETENTION_MAX_RUNTIME_S
    totals: Counter[str] = Counter()
    cursor: Any = policy.start()
    batches, complete, stopped = 0, False, None
    while True:
        if time.monotonic() >= deadline:
            stopped = "max_runtime"
            break
        if not await ctx.still_leader():
            stopped = "not_leader"
            break
        async with ctx.session_factory() as session, session.begin():
            batch = await policy.batch(
                session, cutoff=cutoff, cursor=cursor, limit=settings.RETENTION_BATCH_SIZE, dry_run=ctx.dry_run
            )
        batches += 1
        cursor = batch.cursor
        for table, n in batch.rows.items():
            totals[table] += n
            if n and not ctx.dry_run:
                RETENTION_ROWS_PRUNED.labels(table=table).inc(n)
        if batch.done:
            complete = True
            break
        await asyncio.sleep(settings.RETENTION_BATCH_PAUSE_S)  # let autovacuum / live traffic breathe
    result: JobResult = {
        "table": policy.table,
        "cutoff": cutoff.isoformat(),
        "would_delete" if ctx.dry_run else "deleted": dict(totals),
        "batches": batches,
        "complete": complete,
    }
    if stopped:
        result["stopped"] = stopped
    log.info("retention.pruned", **result)
    return result
