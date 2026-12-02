"""
PURPOSE:    Reconcile wallet top-ups now, by hand: PENDING top-ups past their deadline -> ask the provider -> credit
            (captured) or expire (ADR 0028).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock as the scheduler)
USED BY:    ops. Scheduled as `wallet.reconcile_topups` (every 5 minutes) by workers.scheduler; no cron needed.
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
        outcome = await run_manually(settings, engine, "wallet.reconcile_topups")
    finally:
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
