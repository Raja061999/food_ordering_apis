"""
PURPOSE:    Run the stale-upload cleanup once, by hand (expire INITIATED uploads older than UPLOAD_STALE_AFTER_S, abort
            their S3 multipart uploads, abort orphan multipart uploads with no row).
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime (same job, same per-job lock as the scheduler)
USED BY:    ops. Scheduled as `media.cleanup_uploads` (every 15 min) by workers.scheduler; no cron needed.

Takes the job's advisory lock: while the scheduler runs this job, a manual run exits with status SKIPPED (exit 2).
"""

from __future__ import annotations

import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine
from app.core.logging import configure_logging
from app.core.storage import S3StorageProvider
from app.scheduler.runtime import run_manually
from scripts._manual import report


async def main() -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    storage = S3StorageProvider(settings)
    try:
        outcome = await run_manually(settings, engine, "media.cleanup_uploads", storage=storage)
    finally:
        await storage.close()
        await engine.dispose()
    return report(outcome)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
