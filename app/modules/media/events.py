"""
PURPOSE:    The media domain events (outbox messages): FileUploaded (-> file processor) and FileProcessed (-> listeners:
            catalog cache, later notifications / search).
LAYER:      modules / media (domain events)
DEPENDS ON: messaging.outbox (OutboxMessage), static_data topics
USED BY:    FileUploadFacade (complete), the upload pipeline (READY / REJECTED), the reaper (re-queue / FAILED)

RULE: payloads carry ids and facts, never storage keys or URLs: consumers load the row (source of truth) by id.
RULE: aggregate = the upload (partition key = upload id), so all events of one file stay ordered on one partition.
RULE: every builder ADVANCES `upload.event_version` (the caller holds the upload's row lock in that transaction) and
      stamps it as `aggregate_version`, so LAST_WRITE_WINS consumers can order the upload's events.
"""

from __future__ import annotations

from app.common.static_data.kafka_topics import Topic
from app.messaging.outbox import OutboxMessage, next_aggregate_version
from app.modules.media.models import FileUpload

AGGREGATE = "file_upload"
FILE_UPLOADED = "FileUploaded"
FILE_PROCESSED = "FileProcessed"


def file_uploaded(upload: FileUpload, *, reason: str = "completed") -> OutboxMessage:
    """Queue the file for post-processing (`reason`: completed | requeued)."""
    return OutboxMessage(
        topic=Topic.FILES_UPLOADED.value,
        event_type=FILE_UPLOADED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(upload.id),
        aggregate_version=next_aggregate_version(upload),
        payload={
            "upload_id": str(upload.id),
            "category": upload.category,
            "content_type": upload.content_type,
            "size_bytes": upload.size_bytes,
            "owner_audience": upload.owner_audience,
            "reason": reason,
            "attempt": upload.processing_attempts + 1,
        },
    )


def file_processed(upload: FileUpload) -> OutboxMessage:
    """Outcome of post-processing: READY, REJECTED (reject_code) or FAILED."""
    return OutboxMessage(
        topic=Topic.FILES_PROCESSED.value,
        event_type=FILE_PROCESSED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(upload.id),
        aggregate_version=next_aggregate_version(upload),
        payload={
            "upload_id": str(upload.id),
            "category": upload.category,
            "state": upload.state,
            "reject_code": upload.reject_code,
            "has_derivatives": bool(upload.derivatives),
        },
    )
