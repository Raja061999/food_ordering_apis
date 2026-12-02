"""
PURPOSE:    FileUpload: one row per uploaded file (any category), tracking its lifecycle and S3 location.
LAYER:      modules / media (persistence)
DEPENDS ON: common.base.models, common.static_data.upload_states
USED BY:    modules.media (repository, facade, proxy, cleanup), modules.catalog (product image attach)

SAFETY: the user's filename never reaches S3 (key = {category}/{yyyy}/{mm}/{id}); `filename` is sanitized and
        used only for display / Content-Disposition. Ownership = (owner_audience, owner_id): IDOR checks use both.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.upload_rules import UploadCategory
from app.common.static_data.upload_states import FileUploadState

_STATE = "state IN ('" + "', '".join(FileUploadState) + "')"
_CATEGORY = "category IN ('" + "', '".join(UploadCategory) + "')"


class FileUpload(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An upload and where it is in its lifecycle (State pattern: modules/media/states.py)."""

    __tablename__ = "file_uploads"
    # created_at/updated_at come back in the INSERT/UPDATE ... RETURNING (no lazy load after commit in async code)
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy declarative attribute

    owner_audience: Mapped[str] = mapped_column(String(16), nullable=False)  # admin | customer
    owner_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default=FileUploadState.INITIATED)
    bucket: Mapped[str] = mapped_column(String(63), nullable=False)
    object_key: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), default=None)  # client-declared; verified in 3b-2
    s3_upload_id: Mapped[str | None] = mapped_column(String(1024), default=None)
    part_size: Mapped[int] = mapped_column(Integer, nullable=False)
    part_count: Mapped[int] = mapped_column(Integer, nullable=False)
    etag: Mapped[str | None] = mapped_column(String(80), default=None)
    via_stream: Mapped[bool] = mapped_column(nullable=False, default=False, server_default="false")
    reject_reason: Mapped[str | None] = mapped_column(String(200), default=None)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # post-processing (3b-2)
    reject_code: Mapped[str | None] = mapped_column(String(32), default=None)  # static_data RejectReason
    processing_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    content_sha256: Mapped[str | None] = mapped_column(String(64), default=None)  # computed while streaming
    image_width: Mapped[int | None] = mapped_column(Integer, default=None)
    image_height: Mapped[int | None] = mapped_column(Integer, default=None)
    # Aggregate version for events (ADR 0015): +1 for every event emitted about this upload, in the transaction that
    # holds the row lock. LAST_WRITE_WINS consumers skip anything not newer.
    event_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # private-bucket keys of generated files, e.g. {"main": ".../main.webp", "thumb_200": ..., "thumb_800": ...}
    derivatives: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    __table_args__ = (
        CheckConstraint(_STATE, name="state"),
        CheckConstraint(_CATEGORY, name="category"),
        CheckConstraint("owner_audience IN ('admin', 'customer')", name="owner_audience"),
        CheckConstraint("size_bytes > 0 AND part_size > 0 AND part_count BETWEEN 1 AND 10000", name="sizes"),
        CheckConstraint("sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
        Index("uq_file_uploads_object_key", "bucket", "object_key", unique=True),
        # PERF: "my uploads" list, newest first.
        Index("ix_file_uploads_owner", "owner_audience", "owner_id", "created_at"),
        # PERF: the cleanup job scans only unfinished uploads (tiny partial index).
        Index("ix_file_uploads_initiated", "created_at", postgresql_where=text("state = 'INITIATED'")),
        # PERF: the reaper scans only uploads stuck in PROCESSING.
        Index("ix_file_uploads_processing", "processing_started_at", postgresql_where=text("state = 'PROCESSING'")),
        # PERF (9c-3): the delivery-photo purge job reads only LIVE delivery photos (objects still on storage).
        Index(
            "ix_file_uploads_delivery_photo_live",
            "created_at",
            postgresql_where=text("category = 'delivery_photo' AND state IN ('READY', 'FAILED')"),
        ),
    )
