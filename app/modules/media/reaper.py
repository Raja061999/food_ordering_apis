"""
PURPOSE:    Reaper for uploads stuck in PROCESSING (worker died for good, scanner down for hours, event dead-lettered):
            re-queue them through the outbox, or mark them FAILED after UPLOAD_PROCESSING_MAX_ATTEMPTS.
LAYER:      modules / media (job)
DEPENDS ON: modules.media (repository, states, events), core.locks
USED BY:    scheduler job `media.reap_processing` (every 5 min), scripts/reap_processing.py (manual), tests

SAFETY: one run at a time (try-advisory lock); rows claimed FOR UPDATE SKIP LOCKED (a row being finished by the
        processor right now is skipped). Re-queue = a NEW files.uploaded event in the outbox, same transaction as
        the attempt bump, so the bump and the event exist together or not at all.
RULE: FAILED keeps the object (our side failed; the file may be fine) but it is never usable; REJECTED deletes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.common.static_data.upload_states import FileUploadState, RejectReason
from app.core.config import Settings
from app.core.locks import AdvisoryNamespace, try_advisory_xact_lock
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.media import events as media_events
from app.modules.media.models import FileUpload
from app.modules.media.states import state_of

log = get_logger("app.media")
BATCH = 200


@dataclass(slots=True)
class ReapReport:
    requeued: int = 0
    failed: int = 0
    skipped_locked_run: bool = False


async def reap_processing(uow: UnitOfWork, settings: Settings) -> ReapReport:
    report = ReapReport()
    if not await try_advisory_xact_lock(uow.session, AdvisoryNamespace.MEDIA_REAPER, "processing"):
        report.skipped_locked_run = True
        return report
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=settings.UPLOAD_PROCESSING_TIMEOUT_S)
    rows = (
        await uow.session.scalars(
            select(FileUpload)
            .where(FileUpload.state == FileUploadState.PROCESSING, FileUpload.processing_started_at < cutoff)
            .order_by(FileUpload.processing_started_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    ).all()  # PERF: ix_file_uploads_processing (partial on PROCESSING)
    for upload in rows:
        if upload.processing_attempts < settings.UPLOAD_PROCESSING_MAX_ATTEMPTS:
            uow.add_event(media_events.file_uploaded(upload, reason="requeued"))
            upload.processing_attempts += 1
            upload.processing_started_at = now
            report.requeued += 1
        else:
            state_of(upload).move(upload, FileUploadState.FAILED)
            upload.reject_code = RejectReason.PROCESSING_TIMEOUT
            upload.reject_reason = (
                f"still PROCESSING after {upload.processing_attempts} attempts "
                f"of {settings.UPLOAD_PROCESSING_TIMEOUT_S} s"
            )
            upload.processed_at = now
            uow.add_event(media_events.file_processed(upload))
            report.failed += 1
    await uow.commit()
    if rows:
        log.warning("media.reaper", requeued=report.requeued, failed=report.failed)
    return report
