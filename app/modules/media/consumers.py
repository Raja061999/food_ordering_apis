"""
PURPOSE:    Media Kafka consumers: FileProcessingConsumer (files.uploaded -> pipeline -> READY/REJECTED) and
            FilesProcessedListener (files.processed -> catalog cache invalidation when a product uses the file).
LAYER:      modules / media (messaging adapters)
DEPENDS ON: messaging.base_consumer (Template Method), modules.media.pipeline, catalog events (EventBus)
USED BY:    workers/media_worker.py, tests

RETRY TIERS (Phase 4a): each consumer's retry tiers are consumed by their OWN delay groups
(`{group}.retry.5s|1m|10m`, messaging.consumer_loop) that honour `x-not-before`. A sustained failure (scanner down)
walks 5 s -> 1 m -> 10 m (each +-20 %) and lands in the DLQ while the file stays PROCESSING (never READY); the
reaper re-queues it later (scripts/reap_processing.py).
"""

from __future__ import annotations

import time
import uuid
from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.events.bus import EventBus
from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import FILE_PROCESSING_DURATION, FILE_PROCESSING_OUTCOMES
from app.core.scanner import VirusScanner
from app.core.storage import StorageProvider
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Publisher
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.retry_policy import NonRetryableError
from app.modules.catalog.events import CatalogChanged
from app.modules.catalog.models import Product
from app.modules.media.imaging import ImageProcessor
from app.modules.media.pipeline import CONSUMER, PreparedFile, pipeline_for

log = get_logger("app.media")


def _upload_id(envelope: EventEnvelope) -> uuid.UUID:
    try:
        return uuid.UUID(str(envelope.payload["upload_id"]))
    except (KeyError, ValueError) as exc:
        raise NonRetryableError("payload has no valid upload_id") from exc  # retrying cannot fix the payload


class FileProcessingConsumer(IdempotentDbConsumer):
    """
    files.uploaded -> BaseUploadPipeline in two phases: prepare (claim + signature + scan + derivatives, NO transaction
    held) then apply (READY / REJECTED + processed_events + files.processed in one short transaction).

    ordering = LAST_WRITE_WINS: each event carries the upload's `event_version`; an older event than the one already
    applied (e.g. a replayed files.uploaded after a reaper re-queue was handled) is skipped as STALE.
    """

    topics: ClassVar[tuple[str, ...]] = (Topic.FILES_UPLOADED.value,)
    group_id: ClassVar[str] = "media-file-processor"
    consumer_name: ClassVar[str] = CONSUMER  # processed_events key (unchanged since 3b-2)
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.LAST_WRITE_WINS
    max_records: ClassVar[int] = 10  # files are heavy: small batches keep max.poll.interval safe

    def __init__(
        self,
        settings: Settings,
        publisher: Publisher,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        storage: StorageProvider,
        scanner: VirusScanner,
        images: ImageProcessor,
    ) -> None:
        super().__init__(settings, publisher, session_factory=session_factory)
        self.storage = storage
        self.scanner = scanner
        self.images = images

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> PreparedFile:
        upload_id = _upload_id(envelope)
        category = str(envelope.payload.get("category", ""))
        pipeline = pipeline_for(
            category,
            session_factory=self.session_factory,
            storage=self.storage,
            scanner=self.scanner,
            settings=self.settings,
            images=self.images,
        )
        started = time.monotonic()
        try:
            prepared = await pipeline.prepare(envelope.event_id, upload_id)
        except Exception as exc:
            self._observe(envelope, record, category, "error", type(exc).__name__, started)
            raise  # routed by the template (retry tier / DLQ); the file stays PROCESSING
        prepared.started = started
        return prepared

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: PreparedFile) -> None:
        await prepared.pipeline.apply_in(uow, prepared)

    async def after_commit(self, envelope: EventEnvelope, prepared: PreparedFile) -> None:
        await prepared.pipeline.after_commit(prepared)
        result = prepared.result()
        category = prepared.ctx.upload.category if prepared.ctx else str(envelope.payload.get("category", ""))
        self._observe(envelope, None, category, result.outcome, result.reason, prepared.started)

    def _observe(
        self,
        envelope: EventEnvelope,
        record: InboundRecord | None,
        category: str,
        outcome: str,
        reason: str | None,
        started: float,
    ) -> None:
        duration = time.monotonic() - started
        FILE_PROCESSING_DURATION.labels(category=category, outcome=outcome).observe(duration)
        FILE_PROCESSING_OUTCOMES.labels(category=category, outcome=outcome, reason=reason or "").inc()
        log.info(
            "media.file_processed",
            event_id=str(envelope.event_id),
            file_id=str(envelope.payload.get("upload_id")),
            category=category,
            outcome=outcome,
            reason=reason,
            attempt=record.attempt if record else None,
            duration_ms=round(duration * 1000),
        )


class FilesProcessedListener(BaseKafkaConsumer):
    """
    PATTERN: Observer (cross-process): reacts to files.processed. If a product's image comes from that upload, it
    publishes CatalogChanged on this process's EventBus; the CatalogCacheInvalidator observer bumps the catalog
    cache version in Redis, which every API process reads, so customers see the new image state.

    Today attaching requires READY, so this mostly fires for future re-processing (e.g. re-scan with new virus
    signatures); it is cheap and idempotent (a version bump twice is harmless), so no processed_events row.
    """

    topics: ClassVar[tuple[str, ...]] = (Topic.FILES_PROCESSED.value,)
    group_id: ClassVar[str] = "catalog-cache-files"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE  # a cache version bump: order-free

    def __init__(
        self,
        settings: Settings,
        publisher: Publisher,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        events: EventBus,
    ) -> None:
        super().__init__(settings, publisher)
        self.session_factory = session_factory
        self.events = events

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        upload_id = _upload_id(envelope)
        async with self.session_factory() as session:
            used_by: list[Any] = list(
                (
                    await session.scalars(
                        select(Product.id).where(Product.image_key.like(f"products/%/{upload_id}/%")).limit(50)
                    )
                ).all()
            )
        if used_by:
            await self.events.publish(CatalogChanged(outlet_id=None, reason="file.processed"))
        log.info(
            "media.files_processed_seen",
            file_id=str(upload_id),
            state=envelope.payload.get("state"),
            products=len(used_by),
        )
