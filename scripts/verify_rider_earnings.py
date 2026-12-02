"""
PURPOSE:    Verify rider pay (9c-2a, ADR 0044): the stored earnings balance / pay period = the ledger's sums, every
            EARNING = its price recomputed from the rate card in force when the delivery finished and the delivery's
            stored facts, every DEDUCTION = its cash RESOLUTION, no variance resolved past its shortfall, every
            approved adjustment = exactly one ledger row of its amount, no finished delivery with neither an EARNING
            nor a pending row, no pending row paid already or left waiting once a card covers it (since
            RIDER_EARNINGS_VERIFY_FROM, older than RIDER_EARNINGS_LAG_MINUTES). READ-ONLY: it never repairs (a
            correction is an adjustment, a human decision).
LAYER:      scripts (ops job)
DEPENDS ON: modules.delivery.pay_jobs, scheduler (the per-job lock)
USED BY:    ops (`uv run python scripts/verify_rider_earnings.py`); exit 1 when a problem was found, 2 when the job
            lock is held. Scheduled report-only as `delivery.earnings_verify` (daily 04:30 UTC, gauge
            rider_earnings_drift).

Full scans of rider_earnings_ledger: run off-peak (or against a replica). Takes the same per-job lock as the
scheduled run, so the two never overlap.
"""

from __future__ import annotations

import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.modules.delivery.pay_jobs import verify_rider_earnings
from app.scheduler.jobs import job_lock
from app.scheduler.leader import holding


async def main() -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        async with holding(job_lock(settings, "delivery.earnings_verify")) as held:
            if not held.acquired:
                print("skipped: the scheduled delivery.earnings_verify run (or another manual run) holds the job lock")
                return 2
            async with build_session_factory(engine)() as session, session.begin():
                problems = await verify_rider_earnings(session, settings)
    finally:
        await engine.dispose()
    for p in problems:
        print(f"{p.check} {p.ref}: {p.detail}")
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
