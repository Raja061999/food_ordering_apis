"""
PURPOSE:    Recount every coupon's reserved / redeemed uses from coupon_redemptions and report counter drift.
LAYER:      scripts (ops job)
DEPENDS ON: modules.coupons.maintenance
USED BY:    ops (`uv run python scripts/verify_coupon_counters.py [--fix]`); exit 1 when drift was found, 2 when the
            job lock is held. Scheduled REPORT-ONLY as `coupons.verify_counters` (daily 03:30 UTC, metric
            coupon_counter_drift); repairs (--fix) stay a human decision.

Full scan of coupon_redemptions: run off-peak (or against a replica without --fix). Takes the same per-job lock as
the scheduled run, so the two never overlap.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.modules.coupons.maintenance import verify_counters
from app.scheduler.jobs import job_lock
from app.scheduler.leader import holding


async def main(fix: bool) -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        async with holding(job_lock(settings, "coupons.verify_counters")) as held:
            if not held.acquired:
                print("skipped: the scheduled coupons.verify_counters run (or another manual run) holds the job lock")
                return 2
            drift = await verify_counters(build_session_factory(engine), settings, fix=fix)
    finally:
        await engine.dispose()
    for d in drift:
        print(
            f"DRIFT {d.code} ({d.coupon_id}): reserved {d.stored_reserved} -> {d.actual_reserved}, "
            f"redeemed {d.stored_redeemed} -> {d.actual_redeemed}" + (" [fixed]" if fix else "")
        )
    print(f"coupons_with_drift={len(drift)} fixed={fix and bool(drift)}")
    return 1 if drift and not fix else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix", action="store_true", help="rewrite drifted counters (under the coupon row lock)")
    sys.exit(asyncio.run(main(parser.parse_args().fix)))
