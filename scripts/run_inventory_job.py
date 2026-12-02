"""
PURPOSE:    Run one of the 8c-2 inventory jobs now, by hand (ADR 0037): `inventory.expiry_watch` (expiry alerts),
            `inventory.low_stock_digest` (the morning digest; only outlets past their local digest hour without one
            today), `inventory.verify` (on_hand = batches, reserved = held; report-only).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock and SET LOCAL timeouts as the scheduler)
USED BY:    ops: `uv run python scripts/run_inventory_job.py inventory.expiry_watch`. Scheduled by workers.scheduler.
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

JOBS = ("inventory.expiry_watch", "inventory.low_stock_digest", "inventory.verify")


async def main(name: str) -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        outcome = await run_manually(settings, engine, name)
    finally:
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in JOBS:
        sys.exit(f"usage: run_inventory_job.py {{{' | '.join(JOBS)}}}")
    sys.exit(asyncio.run(main(sys.argv[1])))
