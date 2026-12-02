"""
PURPOSE:    Stale-upload cleanup: expire INITIATED uploads older than UPLOAD_STALE_AFTER_S (abort their S3 multipart
            upload) and abort orphan multipart uploads that have no live row (e.g. crash between S3 and the DB).
LAYER:      modules / media (job)
DEPENDS ON: core.storage, core.locks, modules.media (repository, states)
USED BY:    scheduler job `media.cleanup_uploads` (every 15 min), scripts/cleanup_uploads.py (manual), tests

SAFETY: one run at a time (try-advisory lock: a second concurrent run exits immediately); rows are claimed with
        FOR UPDATE SKIP LOCKED, so an upload being completed right now is skipped, never expired under the user.
Defense in depth: the bucket lifecycle rule AbortIncompleteMultipartUpload (1 day, docs/s3-lifecycle.json) frees
storage even if this job never runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.common.static_data.upload_states import FileUploadState
from app.core.config import Settings
from app.core.locks import AdvisoryNamespace, try_advisory_xact_lock
from app.core.logging import get_logger
from app.core.storage import StorageProvider
from app.core.uow import UnitOfWork
from app.modules.media.repository import FileUploadRepository
from app.modules.media.states import state_of

log = get_logger("app.media")
BATCH = 200


@dataclass(slots=True)
class CleanupReport:
    """What one run did."""

    expired: int = 0
    orphans_aborted: int = 0
    skipped_locked_run: bool = False
    errors: list[str] = field(default_factory=list)


async def cleanup_stale_uploads(uow: UnitOfWork, storage: StorageProvider, settings: Settings) -> CleanupReport:
    """Expire stale rows, then abort orphan multipart uploads. Safe to run concurrently (second run no-ops)."""
    report = CleanupReport()
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.UPLOAD_STALE_AFTER_S)
    repo = uow.repo(FileUploadRepository)
    if not await try_advisory_xact_lock(uow.session, AdvisoryNamespace.MEDIA_CLEANUP, "uploads"):
        report.skipped_locked_run = True
        return report

    # STEP 1: rows that never completed.
    while True:
        rows = await repo.stale_initiated(older_than=cutoff, limit=BATCH)
        for upload in rows:
            state_of(upload).move(upload, FileUploadState.EXPIRED)
            if upload.s3_upload_id:
                await storage.abort_multipart(upload.bucket, upload.object_key, upload.s3_upload_id)
        await uow.session.flush()
        report.expired += len(rows)
        if len(rows) < BATCH:
            break

    # STEP 2: multipart uploads on S3 with no INITIATED row (DB write failed after create_multipart, or the row was
    # deleted). Only uploads older than the cutoff: a brand-new one may belong to a request still in flight.
    pending = [p for p in await storage.list_multipart(settings.S3_BUCKET) if p.initiated < cutoff]
    live = await repo.live_upload_ids([p.upload_id for p in pending])
    for orphan in (p for p in pending if p.upload_id not in live):
        await storage.abort_multipart(settings.S3_BUCKET, orphan.key, orphan.upload_id)
        report.orphans_aborted += 1
    await uow.commit()
    log.info("media.cleanup", expired=report.expired, orphans_aborted=report.orphans_aborted)
    return report
