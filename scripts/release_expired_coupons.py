"""
PURPOSE:    Release every expired coupon reservation now, by hand (checkout also releases them lazily under the
            coupon lock).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock as the scheduler)
USED BY:    ops. Scheduled as `coupons.release_expired` (every 5 min) by workers.scheduler; no cron needed.
"""

from __future__ import annotations

import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine
from app.core.logging import configure_logging
from app.scheduler.runtime import run_manually
from scripts._manual import report


async def main() -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        outcome = await run_manually(settings, engine, "coupons.release_expired")
    finally:
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
