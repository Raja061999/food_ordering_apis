"""
PURPOSE:    FileUploadFacade: the whole upload use case behind a few calls (init, parts/resume, complete, abort,
            server-streamed fallback, get, list) for both API surfaces.
LAYER:      modules / media (application facade)
DEPENDS ON: core.storage (StorageProvider adapter), modules.media (states, chunks, repository), static_data rules
USED BY:    modules.media.router_admin, modules.media.router_customer

FLOW (SPEC 2.9, primary): init -> client PUTs parts straight to S3 with presigned URLs (Content-Length signed, so
      each part is exactly the planned size) -> complete -> CompleteMultipartUpload (S3 checks every ETag) ->
      HEAD (size) -> ranged GET of the first 4 KB (magic bytes vs declared type) -> UPLOADED, or REJECTED + object
      deleted. Post-processing (virus scan, thumbnails -> READY) is 3b-2.
SAFETY: the API never handles file bytes in the primary flow; in the fallback it holds at most
        (UPLOAD_STREAM_MAX_INFLIGHT_PARTS + 1) parts in memory and enforces the category limit while reading.
SAFETY: transactions never stay open across a client's upload; S3 calls in complete/abort run while the ONE upload
        row is locked FOR UPDATE, so two concurrent completes of the same upload serialize.
"""

from __future__ import annotations

import asyncio
import math
import re
import unicodedata
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from starlette.requests import ClientDisconnect

from app.common.ids import uuid7
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.upload_rules import (
    EXTENSION_TYPES,
    MAGIC_SNIFF_BYTES,
    PART_SIZE_BYTES,
    SURFACE_CATEGORIES,
    UPLOAD_RULES,
    UploadCategory,
    extension_of,
    object_key,
    sniff_matches,
)
from app.common.static_data.upload_states import COMPLETED_STATES, FileUploadState, RejectReason
from app.core.config import Settings
from app.core.exceptions import AppError, NotFoundError
from app.core.logging import get_logger
from app.core.storage import InvalidPartsError, StorageProvider, UploadGoneError
from app.core.uow import UnitOfWork
from app.modules.auth.principal import Principal
from app.modules.media import events as media_events
from app.modules.media.access import ReadPolicy
from app.modules.media.chunks import ChunkIterator, SizeLimitExceededError
from app.modules.media.models import FileUpload
from app.modules.media.repository import FileUploadRepository
from app.modules.media.states import UploadStateConflictError, state_of

log = get_logger("app.media")
S = FileUploadState


class UploadNotAllowedError(AppError):
    """422: category not allowed on this surface, extension/type mismatch, or size over the category limit."""

    code = ErrorCode.UPLOAD_NOT_ALLOWED


class UploadTooLargeError(AppError):
    """413 (streamed fallback crossed the category limit)."""

    code = ErrorCode.PAYLOAD_TOO_LARGE


class UploadIncompleteError(AppError):
    """422: the part list is missing parts or S3 rejected an ETag; the upload stays INITIATED (resumable)."""

    code = ErrorCode.UPLOAD_INCOMPLETE


class UploadRejectedError(AppError):
    """422: the assembled object failed a check (size / content); it was deleted and the upload is REJECTED."""

    code = ErrorCode.UPLOAD_REJECTED


@dataclass(frozen=True, slots=True)
class PartUrl:
    """Where to PUT one part (exactly `size` bytes)."""

    part_number: int
    size: int
    url: str


@dataclass(frozen=True, slots=True)
class InitResult:
    """A new upload and its part URLs."""

    upload: FileUpload
    parts: list[PartUrl]
    urls_expire_at: datetime


@dataclass(frozen=True, slots=True)
class ResumeInfo:
    """What is already uploaded and fresh URLs for the rest."""

    upload: FileUpload
    uploaded: list[tuple[int, int, str]]  # (part_number, size, etag)
    missing: list[PartUrl]
    urls_expire_at: datetime


def sanitize_filename(name: str) -> str:
    """
    Display name only (never part of the S3 key). Strips directories and control/quote characters so it is safe in
    a Content-Disposition header; keeps letters, digits, space, dot, dash, underscore; max 100 characters.
    """
    base = re.split(r"[\\/]", name)[-1]
    base = unicodedata.normalize("NFKC", base)
    base = re.sub(r"[^\w .-]", "_", base, flags=re.ASCII).strip(" .") or "file"
    stem, dot, ext = base.rpartition(".")
    if dot and len(ext) <= 10:
        return f"{stem[: 100 - len(ext) - 1]}.{ext}"
    return base[:100]


class FileUploadFacade:
    """
    PATTERN: Facade. Routers call one method per user action; the facade orchestrates validation (static rules),
        the State machine, the repository, the storage Adapter and the transaction.

    WHY: an upload touches S3 (multipart create / presign / complete / head / ranged GET / delete), Postgres (row,
        lock, state), per-category rules and per-surface policy, in a precise order with compensation (abort the S3
        upload when the DB write fails, delete the object when a check fails). Spreading that over routers would
        duplicate it across the admin and customer surfaces and make the failure handling easy to get wrong.

    HOW TO EXTEND: a new consumer (rider KYC, ticket attachments, bulk import) only adds its category to
        SURFACE_CATEGORIES / UPLOAD_RULES; post-processing hooks in after `complete` (3b-2).

    USED BY: modules.media.router_admin, modules.media.router_customer.
    """

    def __init__(self, uow: UnitOfWork, storage: StorageProvider, settings: Settings) -> None:
        self.uow = uow
        self.storage = storage
        self.settings = settings

    @property
    def uploads(self) -> FileUploadRepository:
        return self.uow.repo(FileUploadRepository)

    # ------------------------------------------------------------ validation
    def _validate(
        self,
        principal: Principal,
        category: UploadCategory,
        filename: str,
        content_type: str,
        size: int | None,
        allowed: frozenset[UploadCategory] | None = None,
    ) -> None:
        # RULE: the generic routes accept their surface's categories; a feature route (9c-3: the rider's delivery
        # photo) passes its own `allowed`, so a feature-only category is never uploadable through the generic init.
        if category not in (SURFACE_CATEGORIES[principal.audience.value] if allowed is None else allowed):
            raise UploadNotAllowedError(f"Category {category} cannot be uploaded here.")
        rule = UPLOAD_RULES[category]
        ext = extension_of(filename)
        if ext not in rule.extensions or content_type not in rule.content_types:
            raise UploadNotAllowedError(
                f"{category} accepts {', '.join(sorted(rule.extensions))} ({', '.join(sorted(rule.content_types))})."
            )
        if content_type not in EXTENSION_TYPES.get(ext, frozenset()):
            raise UploadNotAllowedError(f"Extension .{ext} does not match content type {content_type}.")
        if size is not None and size > rule.max_bytes:
            raise UploadNotAllowedError(f"{category} files are limited to {rule.max_bytes // (1024 * 1024)} MB.")

    # ------------------------------------------------------------ reads
    async def get(
        self, principal: Principal, upload_id: uuid.UUID, *, any_owner: bool = False, policy: ReadPolicy | None = None
    ) -> FileUpload:
        upload = await self.uploads.visible(
            upload_id, audience=principal.audience.value, owner_id=principal.subject_id, any_owner=any_owner
        )
        if upload is None:
            raise NotFoundError("Upload not found")
        (policy or ReadPolicy()).require(upload)
        return upload

    async def list_uploads(
        self,
        principal: Principal,
        *,
        any_owner: bool,
        category: str | None,
        limit: int,
        before_id: uuid.UUID | None,
        policy: ReadPolicy | None = None,
    ) -> list[FileUpload]:
        """RULE: sensitive categories the caller may not read are left out of the list entirely."""
        return list(
            await self.uploads.page(
                audience=principal.audience.value,
                owner_id=None if any_owner else principal.subject_id,
                category=category,
                limit=limit,
                before_id=before_id,
                exclude_categories=(policy or ReadPolicy()).hidden,
            )
        )

    # ------------------------------------------------------------ primary flow
    async def init(
        self,
        principal: Principal,
        *,
        category: UploadCategory,
        filename: str,
        content_type: str,
        size: int,
        sha256: str | None,
        allowed: frozenset[UploadCategory] | None = None,
    ) -> InitResult:
        """Validate, create the S3 multipart upload, record it (INITIATED), return one presigned URL per part.
        `allowed`: a feature route's own categories (None: the surface's, SURFACE_CATEGORIES)."""
        self._validate(principal, category, filename, content_type, size, allowed)
        upload_id = uuid7()
        bucket = self.settings.S3_BUCKET
        key = object_key(category, upload_id, datetime.now(UTC))
        plan = list(ChunkIterator.plan(size))
        s3_upload_id = await self.storage.create_multipart(bucket, key, content_type)
        upload = FileUpload(
            id=upload_id,
            owner_audience=principal.audience.value,
            owner_id=principal.subject_id,
            category=category,
            state=S.INITIATED,
            bucket=bucket,
            object_key=key,
            filename=sanitize_filename(filename),
            content_type=content_type,
            size_bytes=size,
            sha256=sha256,
            s3_upload_id=s3_upload_id,
            part_size=PART_SIZE_BYTES,
            part_count=len(plan),
        )
        try:
            self.uow.session.add(upload)
            await self.uow.commit()
        except Exception:
            # Compensation: no row -> the S3 upload would be an orphan until the lifecycle rule; abort it now.
            await self._quiet_abort(bucket, key, s3_upload_id)
            raise
        parts = await self._presign(upload, plan)
        log.info("media.upload_initiated", upload_id=str(upload.id), category=category, size=size, parts=len(plan))
        return InitResult(upload, parts, self._urls_expire_at())

    async def resume(self, principal: Principal, upload_id: uuid.UUID) -> ResumeInfo:
        """Parts already on S3 + fresh URLs for the missing ones (client crashed / URLs expired)."""
        upload = await self.get(principal, upload_id)
        state_of(upload).require_parts()
        if upload.via_stream or not upload.s3_upload_id:
            raise UploadStateConflictError("A streamed upload cannot be resumed with part URLs.")
        try:
            done = await self.storage.list_parts(upload.bucket, upload.object_key, upload.s3_upload_id)
        except UploadGoneError as exc:
            raise UploadStateConflictError("The upload no longer exists on storage; start a new one.") from exc
        plan = list(ChunkIterator.plan(upload.size_bytes, upload.part_size))
        expected = dict(plan)
        complete = {p.part_number for p in done if expected.get(p.part_number) == p.size}
        missing = [(n, s) for n, s in plan if n not in complete]
        return ResumeInfo(
            upload,
            [(p.part_number, p.size, p.etag) for p in done if p.part_number in complete],
            await self._presign(upload, missing),
            self._urls_expire_at(),
        )

    async def complete(self, principal: Principal, upload_id: uuid.UUID, parts: list[tuple[int, str]]) -> FileUpload:
        """Assemble and verify. Idempotent: completing an already UPLOADED/READY upload returns it unchanged."""
        upload = await self._locked(principal, upload_id)
        if upload.state in COMPLETED_STATES:
            return upload  # retry after a lost response (whether or not processing already started/finished)
        state_of(upload).require_parts()
        numbers = sorted(n for n, _ in parts)
        if numbers != list(range(1, upload.part_count + 1)):
            missing = sorted(set(range(1, upload.part_count + 1)) - set(numbers))
            raise UploadIncompleteError(
                f"Expected parts 1..{upload.part_count} exactly once" + (f"; missing {missing[:20]}" if missing else "")
            )
        assert upload.s3_upload_id is not None  # noqa: S101 - INITIATED non-stream rows always have one
        try:
            await self.storage.complete_multipart(upload.bucket, upload.object_key, upload.s3_upload_id, sorted(parts))
        except InvalidPartsError as exc:
            raise UploadIncompleteError(f"Storage rejected the part list ({exc}). Re-upload and retry.") from exc
        except UploadGoneError:
            # Completed earlier but our commit was lost? Then the object exists: continue verifying it.
            if await self.storage.head(upload.bucket, upload.object_key) is None:
                state_of(upload).move(upload, S.EXPIRED)
                await self.uow.commit()
                raise UploadStateConflictError("The upload no longer exists on storage; start a new one.") from None
        return await self._verify_and_finish(upload)

    async def abort(self, principal: Principal, upload_id: uuid.UUID) -> FileUpload:
        """Cancel an unfinished upload (frees the parts on S3). Idempotent for ABORTED."""
        upload = await self._locked(principal, upload_id)
        if upload.state == S.ABORTED:
            return upload
        state_of(upload).move(upload, S.ABORTED)
        if upload.s3_upload_id:
            await self.storage.abort_multipart(upload.bucket, upload.object_key, upload.s3_upload_id)
        await self.uow.commit()
        log.info("media.upload_aborted", upload_id=str(upload.id))
        return upload

    # ------------------------------------------------------------ fallback: server-streamed
    async def stream_upload(
        self,
        principal: Principal,
        *,
        category: UploadCategory,
        filename: str,
        content_type: str,
        declared_size: int | None,
        body: AsyncIterator[bytes],
    ) -> FileUpload:
        """
        Stream the request body to S3 as multipart parts (no file on disk, flat memory). The row is committed
        BEFORE the first byte is read, so a crash mid-stream leaves an INITIATED row the cleanup job will expire.
        """
        self._validate(principal, category, filename, content_type, declared_size)
        max_bytes = UPLOAD_RULES[category].max_bytes
        upload_id = uuid7()
        bucket = self.settings.S3_BUCKET
        key = object_key(category, upload_id, datetime.now(UTC))
        s3_upload_id = await self.storage.create_multipart(bucket, key, content_type)
        planned = declared_size or max_bytes
        upload = FileUpload(
            id=upload_id,
            owner_audience=principal.audience.value,
            owner_id=principal.subject_id,
            category=category,
            state=S.INITIATED,
            bucket=bucket,
            object_key=key,
            filename=sanitize_filename(filename),
            content_type=content_type,
            size_bytes=planned,
            s3_upload_id=s3_upload_id,
            part_size=PART_SIZE_BYTES,
            part_count=math.ceil(planned / PART_SIZE_BYTES),
            via_stream=True,
        )
        try:
            self.uow.session.add(upload)
            await self.uow.commit()
        except Exception:
            await self._quiet_abort(bucket, key, s3_upload_id)
            raise

        chunks = ChunkIterator(body, max_bytes=max_bytes)
        try:
            etags = await self._pump(upload, chunks)
        except SizeLimitExceededError:
            await self._end_stream(upload, S.REJECTED, "larger than the category limit", RejectReason.TOO_LARGE)
            raise UploadTooLargeError(f"{category} files are limited to {max_bytes // (1024 * 1024)} MB.") from None
        except (ClientDisconnect, asyncio.CancelledError):
            await self._end_stream(upload, S.ABORTED, None, None)
            raise
        if declared_size is not None and chunks.total != declared_size:
            await self._end_stream(
                upload, S.REJECTED, "body length differs from the declared size", RejectReason.SIZE_MISMATCH
            )
            raise UploadRejectedError("Received a different number of bytes than declared.")

        upload = await self._locked_by_id(upload.id)
        upload.size_bytes, upload.part_count = chunks.total, len(etags)
        await self.storage.complete_multipart(bucket, key, s3_upload_id, etags)
        return await self._verify_and_finish(upload)

    async def _pump(self, upload: FileUpload, chunks: ChunkIterator) -> list[tuple[int, str]]:
        """Upload parts with at most UPLOAD_STREAM_MAX_INFLIGHT_PARTS in flight (bounded memory + backpressure)."""
        assert upload.s3_upload_id is not None  # noqa: S101
        slots = asyncio.Semaphore(self.settings.UPLOAD_STREAM_MAX_INFLIGHT_PARTS)
        tasks: list[asyncio.Task[tuple[int, str]]] = []

        async def send(number: int, data: bytes) -> tuple[int, str]:
            try:
                assert upload.s3_upload_id is not None  # noqa: S101
                return number, await self.storage.upload_part(
                    upload.bucket, upload.object_key, upload.s3_upload_id, number, data
                )
            finally:
                slots.release()

        try:
            async for part in chunks:
                await slots.acquire()  # backpressure: stop reading the body while N parts are uploading
                tasks.append(asyncio.create_task(send(part.number, part.data)))
                del part
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _end_stream(
        self, upload: FileUpload, state: FileUploadState, reason: str | None, code: RejectReason | None
    ) -> None:
        """Abort the S3 upload and record the outcome (survives a cancelled request via shield)."""

        async def finish() -> None:
            row = await self._locked_by_id(upload.id)
            state_of(row).move(row, state)
            row.reject_reason = reason
            row.reject_code = code
            if row.s3_upload_id:
                await self._quiet_abort(row.bucket, row.object_key, row.s3_upload_id)
            await self.uow.commit()

        await asyncio.shield(finish())
        log.info("media.stream_ended", upload_id=str(upload.id), state=state, reason=reason)

    # ------------------------------------------------------------ verification (both flows)
    async def _verify_and_finish(self, upload: FileUpload) -> FileUpload:
        info = await self.storage.head(upload.bucket, upload.object_key)
        if info is None or info.size != upload.size_bytes:
            return await self._reject(
                upload,
                f"size {info.size if info else 'missing'} != declared {upload.size_bytes}",
                RejectReason.SIZE_MISMATCH,
            )
        sniff_end = min(info.size, MAGIC_SNIFF_BYTES) - 1
        head = await self.storage.read_range(upload.bucket, upload.object_key, 0, sniff_end)
        if not sniff_matches(upload.content_type, head):
            return await self._reject(
                upload, f"content does not look like {upload.content_type}", RejectReason.SIGNATURE_MISMATCH
            )
        state_of(upload).move(upload, S.UPLOADED)
        upload.etag = info.etag.strip('"')
        upload.uploaded_at = datetime.now(UTC)
        # SAFETY: UPLOADED + the `files.uploaded` outbox row commit together: no file is ever left unqueued, and
        # Kafka being down never fails the request (the outbox publisher catches up).
        self.uow.add_event(media_events.file_uploaded(upload))
        await self.uow.commit()
        log.info("media.upload_completed", upload_id=str(upload.id), size=info.size, via_stream=upload.via_stream)
        return upload

    async def _reject(self, upload: FileUpload, reason: str, code: RejectReason) -> FileUpload:
        """SAFETY: a file that failed a check is deleted, never left readable."""
        state_of(upload).move(upload, S.REJECTED)
        upload.reject_reason = reason[:200]
        upload.reject_code = code
        await self.storage.delete(upload.bucket, upload.object_key)
        await self.uow.commit()
        log.warning("media.upload_rejected", upload_id=str(upload.id), reason=reason)
        raise UploadRejectedError(f"File rejected: {reason}.")

    # ------------------------------------------------------------ helpers
    async def _locked(self, principal: Principal, upload_id: uuid.UUID) -> FileUpload:
        upload = await self.uploads.visible(
            upload_id,
            audience=principal.audience.value,
            owner_id=principal.subject_id,
            any_owner=False,
            for_update=True,
        )
        if upload is None:
            raise NotFoundError("Upload not found")
        return upload

    async def _locked_by_id(self, upload_id: uuid.UUID) -> FileUpload:
        upload = await self.uploads.get(upload_id, for_update=True)
        if upload is None:
            raise NotFoundError("Upload not found")
        return upload

    async def _presign(self, upload: FileUpload, plan: list[tuple[int, int]]) -> list[PartUrl]:
        assert upload.s3_upload_id is not None  # noqa: S101
        ttl = self.settings.UPLOAD_PART_URL_TTL_S
        return [
            PartUrl(
                n,
                size,
                await self.storage.presign_part(upload.bucket, upload.object_key, upload.s3_upload_id, n, size, ttl),
            )
            for n, size in plan
        ]

    def _urls_expire_at(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.settings.UPLOAD_PART_URL_TTL_S)

    async def _quiet_abort(self, bucket: str, key: str, s3_upload_id: str) -> None:
        try:
            await self.storage.abort_multipart(bucket, key, s3_upload_id)
        except AppError:
            log.warning("media.abort_failed", key=key)  # the cleanup job / lifecycle rule will catch it
