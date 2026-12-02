"""
PURPOSE:    ProtectedStorageProxy: download access to uploads, gated by ownership / permission and upload state.
LAYER:      modules / media (application)
DEPENDS ON: core.storage (StorageProvider), modules.media (repository, states)
USED BY:    modules.media.router_admin (download-url, ranged content), modules.media.router_customer (download-url)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.common.static_data.upload_rules import DERIVATIVE_ONLY_CATEGORIES, SERVED_DERIVATIVE
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.storage import ObjectStream, StorageProvider
from app.core.uow import UnitOfWork
from app.modules.auth.principal import Principal
from app.modules.media.access import ReadPolicy, audit_sensitive_read, is_sensitive
from app.modules.media.models import FileUpload
from app.modules.media.repository import FileUploadRepository
from app.modules.media.states import UploadNotReadyError, state_of


@dataclass(frozen=True, slots=True)
class Served:
    """The object a download actually serves (the original, or for DERIVATIVE_ONLY categories the clean copy)."""

    key: str
    filename: str
    content_type: str


def served_object(upload: FileUpload) -> Served:
    """
    SAFETY (9c-3): a DERIVATIVE_ONLY upload (a delivery photo) is served ONLY as its re-encoded `main` derivative:
    the original keeps the camera's EXIF (GPS). Every route that hands out bytes or a URL goes through here, the
    generic media routes included. No derivative (FAILED before it was built) -> nothing to serve (409).
    """
    if upload.category not in DERIVATIVE_ONLY_CATEGORIES:
        return Served(upload.object_key, upload.filename, upload.content_type)
    key = (upload.derivatives or {}).get(SERVED_DERIVATIVE)
    if not key:
        raise UploadNotReadyError("This photo has no viewable copy.")
    stem = upload.filename.rsplit(".", 1)[0] or "photo"
    return Served(key, f"{stem}.webp", "image/webp")


@dataclass(frozen=True, slots=True)
class DownloadLink:
    """A short-lived presigned GET."""

    url: str
    expires_at: datetime
    upload: FileUpload


class ProtectedStorageProxy:
    """
    PATTERN: Proxy (protection proxy). Same capability as the storage provider's presigned GET / ranged stream,
        but every call first checks WHO may read WHICH object and whether the upload is usable.

    WHY: a presigned URL is a bearer capability: once issued, anyone holding it can download until it expires. So
        the URL must only ever be minted for the owner (or staff with `media:manage`), for verified uploads (never
        INITIATED / REJECTED objects), with a short TTL and `attachment` disposition. Centralising that check means
        no router can presign an arbitrary key by accident.

    HOW TO EXTEND: new access rules (e.g. "a rider may read KYC docs of their own profile") go in `_authorize`;
        sensitive categories (static_data SENSITIVE_CATEGORY_PERMISSION) need their extra permission and are audited.

    USED BY: media routers (download-url on both surfaces, admin ranged content proxy).
    """

    def __init__(self, uow: UnitOfWork, storage: StorageProvider, settings: Settings) -> None:
        self.uow = uow
        self.storage = storage
        self.settings = settings

    async def _authorize(
        self, principal: Principal, upload_id: uuid.UUID, any_owner: bool, policy: ReadPolicy | None
    ) -> FileUpload:
        upload = await self.uow.repo(FileUploadRepository).visible(
            upload_id, audience=principal.audience.value, owner_id=principal.subject_id, any_owner=any_owner
        )
        if upload is None:  # RULE: not yours -> 404 (no id probing)
            raise NotFoundError("Upload not found")
        (policy or ReadPolicy()).require(upload)  # sensitive category: e.g. kyc:read, even for the uploader
        state_of(upload).require_usable()
        return upload

    async def _audit_if_sensitive(
        self, principal: Principal, upload: FileUpload, via: str, byte_range: str | None = None
    ) -> None:
        """SAFETY: every content read of a sensitive file leaves an audit row (committed before the bytes flow)."""
        if is_sensitive(upload):
            audit_sensitive_read(self.uow, principal, upload, via=via, byte_range=byte_range)
            await self.uow.commit()

    async def download_link(
        self, principal: Principal, upload_id: uuid.UUID, *, any_owner: bool, policy: ReadPolicy | None = None
    ) -> DownloadLink:
        upload = await self._authorize(principal, upload_id, any_owner, policy)
        served = served_object(upload)
        await self._audit_if_sensitive(principal, upload, "presigned_url")
        ttl = self.settings.UPLOAD_DOWNLOAD_URL_TTL_S
        url = await self.storage.presign_get(upload.bucket, served.key, ttl, served.filename, served.content_type)
        return DownloadLink(url, datetime.now(UTC) + timedelta(seconds=ttl), upload)

    async def open(
        self,
        principal: Principal,
        upload_id: uuid.UUID,
        byte_range: str | None,
        *,
        any_owner: bool,
        policy: ReadPolicy | None = None,
    ) -> tuple[FileUpload, ObjectStream]:
        """Streamed (ranged) body for the API-side download proxy."""
        upload = await self._authorize(principal, upload_id, any_owner, policy)
        served = served_object(upload)
        await self._audit_if_sensitive(principal, upload, "content_proxy", byte_range)
        stream = await self.storage.open_stream(upload.bucket, served.key, byte_range)
        if stream is None:
            raise NotFoundError("Upload content not found")
        return upload, stream
