"""
PURPOSE:    Post-processing of an uploaded file: UPLOADED -> PROCESSING -> READY | REJECTED (BaseUploadPipeline, a
            Template Method), with category hooks (product images get sanitized WebP derivatives).
LAYER:      modules / media (application)
DEPENDS ON: core.storage, core.scanner, messaging.idempotency, modules.media (states, events, imaging)
USED BY:    modules.media.consumers.FileProcessingConsumer (files.uploaded), tests

IDEMPOTENT + RESUMABLE (at-least-once delivery), two phases (ADR 0015):
  - prepare(): the event is skipped if `processed_events(consumer, event_id)` exists; UPLOADED -> PROCESSING is
    committed in its own short transaction; then the checks run with NO transaction open (a redelivery or a reaper
    re-queue finds PROCESSING and simply runs them again: they are read-only);
  - apply_in(): ONE short transaction writes READY/REJECTED + processed_events + the `files.processed` outbox row.
FAILURES:
  - the FILE is bad (checksum, signature, malware, corrupt/bomb image) -> REJECTED, object deleted, no retry;
  - WE failed (storage blip, scanner down) -> exception -> retry tier; the file stays PROCESSING, never READY.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from abc import ABC
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.upload_rules import MAGIC_SNIFF_BYTES, UploadCategory, sniff_matches
from app.common.static_data.upload_states import TERMINAL_STATES, FileUploadState, RejectReason
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.scanner import ScannerUnavailableError, VirusScanner
from app.core.storage import StorageProvider
from app.core.uow import UnitOfWork
from app.messaging.idempotency import already_processed, record_processed
from app.messaging.retry_policy import RetryableError
from app.modules.media import events as media_events
from app.modules.media.imaging import ImageProcessor, ImageRejectedError
from app.modules.media.models import FileUpload
from app.modules.media.repository import FileUploadRepository
from app.modules.media.states import state_of

log = get_logger("app.media")
S = FileUploadState
CONSUMER = "media.file-processor"
STREAM_CHUNK = 1024 * 1024


class Outcome:
    READY = "ready"
    REJECTED = "rejected"
    SKIPPED = "skipped"  # duplicate event, or the upload is already terminal


class FileRejectedError(Exception):
    """The file failed a check (raised inside a step, turned into REJECTED by the template)."""

    def __init__(self, code: RejectReason, message: str) -> None:
        super().__init__(message)
        self.code = code


class ScannerDownError(RetryableError):
    """No verdict: retry later (the file stays PROCESSING)."""


@dataclass(slots=True)
class PipelineContext:
    """State carried between steps of one run."""

    upload: FileUpload
    event_id: uuid.UUID
    sha256: str | None = None
    derivatives: dict[str, str] = field(default_factory=dict)
    width: int | None = None
    height: int | None = None
    applied: bool = False  # set by finish_in / reject_in when THIS run changed the state


@dataclass(frozen=True, slots=True)
class PipelineResult:
    outcome: str
    upload_id: uuid.UUID
    category: str | None = None
    reason: str | None = None


@dataclass(slots=True)
class PreparedFile:
    """What prepare() decided (READY / REJECTED / SKIPPED) + the context apply_in() needs."""

    outcome: str
    upload_id: uuid.UUID
    ctx: PipelineContext | None
    pipeline: BaseUploadPipeline
    code: RejectReason | None = None
    message: str = ""
    started: float = 0.0  # monotonic, for the duration metric

    @property
    def applied(self) -> bool:
        return self.ctx is not None and self.ctx.applied

    def result(self) -> PipelineResult:
        if self.ctx is None:
            return PipelineResult(Outcome.SKIPPED, self.upload_id)
        if not self.ctx.applied:
            return PipelineResult(Outcome.SKIPPED, self.upload_id, self.ctx.upload.category)
        return PipelineResult(self.outcome, self.upload_id, self.ctx.upload.category, self.code)


class BaseUploadPipeline(ABC):  # noqa: B024 - template with optional hooks only
    """
    PATTERN: Template Method. Two phases (ADR 0015): `prepare()` = claim -> verify_signature -> digest_and_scan ->
        post_process (hook), with NO transaction across the slow work; `apply_in(uow)` = READY / REJECTED in the
        consumer's one short transaction; `after_commit()` deletes a rejected object. `run()` composes them.

    WHY: every category must get idempotency, resumability, hashing, scanning and the reject/delete path exactly
        right; only "what extra work does this category need" differs (images: derivatives; CSV later: row count
        pre-check). Writing the skeleton once means a new category is one small subclass.

    HOW TO EXTEND: subclass, set `categories`, override `post_process(ctx)` (raise FileRejectedError for a bad file,
        any other exception for "retry later"). Register it in `pipeline_for()`.

    USED BY: FileProcessingConsumer via pipeline_for(); ProductImagePipeline, DefaultPipeline.
    """

    categories: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: StorageProvider,
        scanner: VirusScanner,
        settings: Settings,
    ) -> None:
        self.session_factory = session_factory
        self.storage = storage
        self.scanner = scanner
        self.settings = settings

    # ------------------------------------------------------------ the template method (two phases, ADR 0015)
    async def prepare(self, event_id: uuid.UUID, upload_id: uuid.UUID) -> PreparedFile:
        """
        Phase 1, NO transaction held across the slow work: claim (its own short commit; safe to repeat: PROCESSING =
        resume) -> verify_signature -> digest_and_scan -> post_process. Returns the decision for apply_in().
        """
        ctx = await self.claim(event_id, upload_id)
        if ctx is None:
            return PreparedFile(Outcome.SKIPPED, upload_id, None, self)
        try:
            await self.verify_signature(ctx)
            await self.digest_and_scan(ctx)
            await self.post_process(ctx)
        except FileRejectedError as rejected:
            return PreparedFile(Outcome.REJECTED, upload_id, ctx, self, rejected.code, str(rejected))
        except BaseException:
            await self.discard_derivatives(ctx)  # half-built derivatives must not linger; the retry rebuilds them
            raise
        return PreparedFile(Outcome.READY, upload_id, ctx, self)

    async def apply_in(self, uow: UnitOfWork, prepared: PreparedFile) -> None:
        """Phase 2, inside the caller's ONE short transaction (with the processed_events marker): the state change."""
        if prepared.ctx is None:
            return  # nothing to do, ever (the marker remembers it)
        if prepared.outcome == Outcome.REJECTED:
            await self.reject_in(uow, prepared.ctx, prepared.code or RejectReason.CORRUPT_IMAGE, prepared.message)
        else:
            await self.finish_in(uow, prepared.ctx)

    async def after_commit(self, prepared: PreparedFile) -> None:
        """After COMMIT: a rejected file's object and derivatives are deleted (idempotent: deleting twice is fine)."""
        ctx = prepared.ctx
        if ctx is None or prepared.outcome != Outcome.REJECTED or not prepared.applied:
            return
        # SAFETY: a rejected file is deleted, never left readable (after commit: a failed delete leaves an orphan
        # object without any row pointing at it as usable; the row is REJECTED whatever happens).
        await self.storage.delete(ctx.upload.bucket, ctx.upload.object_key)
        await self.discard_derivatives(ctx)
        log.warning(
            "media.file_rejected", upload_id=str(ctx.upload.id), reason=prepared.code, detail=prepared.message[:120]
        )

    async def run(self, event_id: uuid.UUID, upload_id: uuid.UUID) -> PipelineResult:
        """Both phases with the pipeline's own marker transaction (direct callers and tests; the consumer goes through
        IdempotentDbConsumer, which owns the transaction)."""
        prepared = await self.prepare(event_id, upload_id)
        async with UnitOfWork(self.session_factory) as uow:
            if not await record_processed(uow.session, CONSUMER, event_id):
                await uow.rollback()
                return PipelineResult(Outcome.SKIPPED, upload_id)
            await self.apply_in(uow, prepared)
            await uow.commit()
        await self.after_commit(prepared)
        return prepared.result()

    # ------------------------------------------------------------ steps
    async def claim(self, event_id: uuid.UUID, upload_id: uuid.UUID) -> PipelineContext | None:
        """Dedupe, then UPLOADED -> PROCESSING (committed). PROCESSING = resume. Terminal = nothing to do."""
        async with UnitOfWork(self.session_factory) as uow:
            if await already_processed(uow.session, CONSUMER, event_id):
                return None
            upload = await uow.repo(FileUploadRepository).get(upload_id, for_update=True)
            if upload is None or upload.state in TERMINAL_STATES:
                return None  # nothing to do, ever: the apply transaction records the marker
            if upload.state == S.UPLOADED:
                state_of(upload).move(upload, S.PROCESSING)
                upload.processing_attempts += 1
                upload.processing_started_at = datetime.now(UTC)
            elif upload.state != S.PROCESSING:  # INITIATED etc.: the event is ahead of reality; drop it
                return None
            await uow.commit()
            return PipelineContext(upload=upload, event_id=event_id)

    async def verify_signature(self, ctx: PipelineContext) -> None:
        """Re-check the first bytes (cheap ranged GET) and that the object still exists with the right size."""
        up = ctx.upload
        info = await self.storage.head(up.bucket, up.object_key)
        if info is None:
            raise FileRejectedError(RejectReason.OBJECT_MISSING, "stored object is missing")
        if info.size != up.size_bytes:
            raise FileRejectedError(RejectReason.SIZE_MISMATCH, f"stored size {info.size} != {up.size_bytes}")
        head = await self.storage.read_range(up.bucket, up.object_key, 0, min(info.size, MAGIC_SNIFF_BYTES) - 1)
        if not sniff_matches(up.content_type, head):
            raise FileRejectedError(RejectReason.SIGNATURE_MISMATCH, f"content is not {up.content_type}")

    async def digest_and_scan(self, ctx: PipelineContext) -> None:
        """
        ONE streaming pass feeds both SHA-256 and the virus scanner (bounded memory: one chunk at a time; a 200 MB
        file is never held in memory). Then compare the digest with the client's checksum, if one was declared.
        """
        up = ctx.upload
        stream = await self.storage.open_stream(up.bucket, up.object_key, None)
        if stream is None:
            raise FileRejectedError(RejectReason.OBJECT_MISSING, "stored object is missing")
        hasher = hashlib.sha256()

        async def tee() -> AsyncIterator[bytes]:
            async for chunk in stream.chunks:
                hasher.update(chunk)
                yield chunk

        try:
            verdict = await self.scanner.scan(tee())
        except ScannerUnavailableError as exc:
            raise ScannerDownError(str(exc)) from exc
        ctx.sha256 = hasher.hexdigest()
        if up.sha256 and up.sha256 != ctx.sha256:
            raise FileRejectedError(RejectReason.CHECKSUM_MISMATCH, "SHA-256 differs from the declared checksum")
        if not verdict.clean:
            raise FileRejectedError(RejectReason.MALWARE, f"{verdict.scanner} detected {verdict.signature}")

    async def post_process(self, ctx: PipelineContext) -> None:  # noqa: B027 - optional hook, no-op default
        """Category hook (default: nothing)."""

    async def finish_in(self, uow: UnitOfWork, ctx: PipelineContext) -> None:
        """READY + derivatives + the files.processed outbox row, in the caller's transaction."""
        upload = await uow.repo(FileUploadRepository).get(ctx.upload.id, for_update=True)
        if upload is None or upload.state != S.PROCESSING:
            return  # another worker finished it meanwhile (rebalance + redelivery): keep its result
        state_of(upload).move(upload, S.READY)
        upload.content_sha256 = ctx.sha256
        upload.derivatives = ctx.derivatives
        upload.image_width, upload.image_height = ctx.width, ctx.height
        upload.processed_at = datetime.now(UTC)
        uow.add_event(media_events.file_processed(upload))
        ctx.upload = upload
        ctx.applied = True

    async def reject_in(self, uow: UnitOfWork, ctx: PipelineContext, code: RejectReason, message: str) -> None:
        """REJECTED + the outbox row in the caller's transaction (the object is deleted in after_commit)."""
        upload = await uow.repo(FileUploadRepository).get(ctx.upload.id, for_update=True)
        if upload is None or upload.state != S.PROCESSING:
            return
        state_of(upload).move(upload, S.REJECTED)
        upload.reject_code, upload.reject_reason = code, message[:200]
        upload.content_sha256 = ctx.sha256
        upload.processed_at = datetime.now(UTC)
        upload.derivatives = {}
        uow.add_event(media_events.file_processed(upload))
        ctx.applied = True

    async def discard_derivatives(self, ctx: PipelineContext) -> None:
        if ctx.derivatives:
            await self.storage.delete_prefix(ctx.upload.bucket, derivatives_prefix(ctx.upload.id))
            ctx.derivatives = {}


def derivatives_prefix(upload_id: uuid.UUID) -> str:
    """Private-bucket prefix of generated files (never public: attaching copies them out)."""
    return f"derivatives/{upload_id}/"


class DefaultPipeline(BaseUploadPipeline):
    """Categories without extra work (documents, CSV, video): hash + signature + scan only."""


class ProductImagePipeline(BaseUploadPipeline):
    """
    Images: a sanitized main WebP + 800 / 200 px thumbnails (process pool, pixel cap, time budget). Product images,
    and (9c-3) delivery photos: for those the re-encoded `main` is the ONLY copy ever served (EXIF / GPS dropped).
    """

    categories = frozenset({UploadCategory.PRODUCT_IMAGE.value, UploadCategory.DELIVERY_PHOTO.value})

    def __init__(self, *args: object, images: ImageProcessor, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.images = images

    async def post_process(self, ctx: PipelineContext) -> None:
        up = ctx.upload
        data = await self.storage.read_range(up.bucket, up.object_key, 0, up.size_bytes - 1)  # <= 10 MB by rule
        started = time.monotonic()
        try:
            result = await self.images.derivatives(data)
        except ImageRejectedError as exc:
            raise FileRejectedError(exc.code, str(exc)) from exc
        prefix = derivatives_prefix(up.id)
        for name, payload in result.files.items():
            key = f"{prefix}{name}.webp"
            await self.storage.put(up.bucket, key, payload, "image/webp")
            ctx.derivatives[name] = key
        ctx.width, ctx.height = result.width, result.height
        log.info(
            "media.derivatives_built",
            upload_id=str(up.id),
            ms=round((time.monotonic() - started) * 1000),
            sizes={k: len(v) for k, v in result.files.items()},
        )


def pipeline_for(
    category: str,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    storage: StorageProvider,
    scanner: VirusScanner,
    settings: Settings,
    images: ImageProcessor,
) -> BaseUploadPipeline:
    """Factory: the pipeline subclass for a category (DefaultPipeline when no extra work is needed)."""
    if category in ProductImagePipeline.categories:
        return ProductImagePipeline(session_factory, storage, scanner, settings, images=images)
    return DefaultPipeline(session_factory, storage, scanner, settings)
