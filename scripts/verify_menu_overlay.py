"""
PURPOSE:    Compare every outlet's CACHED menu stock overlay with a fresh compute and report drift (Phase 8c-3b,
            ADR 0039). Read-only: drift is reported, never "fixed" (an entry expires within STOCK_OVERLAY_CACHE_TTL_S).
            Exit 1 when drift was found.
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (the SAME job `menu.overlay_verify`: its per-job advisory lock and SET LOCAL timeouts,
            so it never runs twice at once with the scheduled run), modules.catalog.overlay_verify
USED BY:    ops: `uv run python scripts/verify_menu_overlay.py`. Scheduled every 5 min by workers.scheduler.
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
        outcome = await run_manually(settings, engine, "menu.overlay_verify")
    finally:
        await engine.dispose()
    code = report(outcome)
    return 1 if (outcome.result or {}).get("drift") else code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
