"""
PURPOSE:    FileUpload persistence: owned lookups (IDOR-safe), locking, stale-upload scan, owner listing.
LAYER:      modules / media (persistence)
DEPENDS ON: common.base.repository, modules.media.models
USED BY:    modules.media (facade, cleanup), modules.catalog.service (product image)
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.base.repository import BaseRepository
from app.common.static_data.upload_states import FileUploadState
from app.modules.media.models import FileUpload


class FileUploadRepository(BaseRepository[FileUpload]):
    """Uploads."""

    model = FileUpload

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def visible(
        self, upload_id: uuid.UUID, *, audience: str, owner_id: uuid.UUID, any_owner: bool, for_update: bool = False
    ) -> FileUpload | None:
        """
        The upload if the caller may see it: its owner, or (admins with media:manage) any ADMIN-surface upload.
        RULE: someone else's upload is "not found" (404), never "forbidden" (no id probing). PERF: PK.
        """
        stmt = select(FileUpload).where(FileUpload.id == upload_id)
        if any_owner:
            stmt = stmt.where(FileUpload.owner_audience == audience)
        else:
            stmt = stmt.where(FileUpload.owner_audience == audience, FileUpload.owner_id == owner_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt.execution_options(populate_existing=True))).one_or_none()

    async def page(
        self,
        *,
        audience: str,
        owner_id: uuid.UUID | None,
        category: str | None,
        limit: int,
        before_id: uuid.UUID | None,
        exclude_categories: frozenset[str] = frozenset(),
    ) -> Sequence[FileUpload]:
        """Newest first (keyset on UUIDv7). PERF: ix_file_uploads_owner when filtered by owner."""
        stmt = select(FileUpload).where(FileUpload.owner_audience == audience)
        if exclude_categories:
            stmt = stmt.where(FileUpload.category.not_in(exclude_categories))
        if owner_id is not None:
            stmt = stmt.where(FileUpload.owner_id == owner_id)
        if category:
            stmt = stmt.where(FileUpload.category == category)
        if before_id:
            stmt = stmt.where(FileUpload.id < before_id)
        return (await self.session.scalars(stmt.order_by(FileUpload.id.desc()).limit(max(1, min(limit, 100))))).all()

    async def stale_initiated(self, *, older_than: datetime, limit: int) -> Sequence[FileUpload]:
        """
        Unfinished uploads past their deadline, locked for this cleanup run. SKIP LOCKED: an upload that is being
        completed right now (row locked by the request) is skipped, and two cleanup workers never take the same row.
        PERF: ix_file_uploads_initiated (partial on INITIATED).
        """
        stmt = (
            select(FileUpload)
            .where(FileUpload.state == FileUploadState.INITIATED, FileUpload.created_at < older_than)
            .order_by(FileUpload.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return (await self.session.scalars(stmt)).all()

    async def live_upload_ids(self, upload_ids: Sequence[str]) -> set[str]:
        """Which S3 multipart ids still belong to an INITIATED row (the rest are orphans)."""
        if not upload_ids:
            return set()
        rows = await self.session.scalars(
            select(FileUpload.s3_upload_id).where(
                FileUpload.s3_upload_id.in_(upload_ids), FileUpload.state == FileUploadState.INITIATED
            )
        )
        return {r for r in rows.all() if r}
