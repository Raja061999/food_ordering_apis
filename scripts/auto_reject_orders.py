"""
PURPOSE:    Run the auto-reject job now, by hand: PENDING orders nobody accepted within ORDER_ACCEPT_TIMEOUT_S ->
            REJECTED (ACCEPT_TIMEOUT), stock and coupon released, refund due set for the refund job (ADR 0029).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock as the scheduler)
USED BY:    ops. Scheduled as `orders.auto_reject` (every minute) by workers.scheduler; no cron needed.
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
        outcome = await run_manually(settings, engine, "orders.auto_reject")
    finally:
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
