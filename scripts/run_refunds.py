"""
PURPOSE:    Run the refunds job now, by hand: plan refunds for orders that owe money (and late captures), issue them
            to the provider, settle the answers (ADR 0027).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock as the scheduler)
USED BY:    ops. Scheduled as `payments.refunds` (every minute) by workers.scheduler; no cron needed.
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
        outcome = await run_manually(settings, engine, "payments.refunds")
    finally:
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
