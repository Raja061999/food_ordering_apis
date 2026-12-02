"""
PURPOSE:    Verify rider COD cash (9c-1, ADR 0043): the riders' stored balances = the ledger's sums, every collection =
            its order's cash due (captured), every deposit = its drawer movement, every reversal = the exact negative,
            no HELD collection at a zero balance, no delivered COD delivery without its collection
            (since RIDER_CASH_VERIFY_FROM). READ-ONLY: it never repairs (a correction is a reversal or a 9c-2
            adjustment, a human decision).
LAYER:      scripts (ops job)
DEPENDS ON: modules.delivery.cash_jobs, scheduler (the per-job lock)
USED BY:    ops (`uv run python scripts/verify_rider_cash.py`); exit 1 when a problem was found, 2 when the job lock is
            held. Scheduled report-only as `delivery.cash_verify` (daily 04:15 UTC, gauge rider_cash_drift).

Full scans of rider_cash_ledger: run off-peak (or against a replica). Takes the same per-job lock as the scheduled
run (a session advisory lock in the SCHEDULER_JOB namespace), so the two never overlap.
"""

from __future__ import annotations

import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.modules.delivery.cash_jobs import verify_rider_cash
from app.scheduler.jobs import job_lock
from app.scheduler.leader import holding


async def main() -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        async with holding(job_lock(settings, "delivery.cash_verify")) as held:
            if not held.acquired:
                print("skipped: the scheduled delivery.cash_verify run (or another manual run) holds the job lock")
                return 2
            async with build_session_factory(engine)() as session, session.begin():
                problems = await verify_rider_cash(session, settings)
    finally:
        await engine.dispose()
    for p in problems:
        print(f"{p.check} {p.ref}: {p.detail}")
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
