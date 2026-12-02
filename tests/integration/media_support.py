"""
PURPOSE:    Run the REAL post-processing pipeline in-process for the `files.uploaded` events sitting in the outbox (what
            the outbox publisher + media worker do through Kafka), so HTTP-level tests can reach READY without a
            broker. The Kafka path itself is covered by tests/integration/test_outbox_kafka.py.
LAYER:      tests
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.scanner import VirusScanner, build_scanner
from app.core.storage import S3StorageProvider, StorageProvider
from app.messaging.idempotency import already_processed
from app.messaging.outbox import OutboxEvent
from app.modules.media.imaging import ImageProcessor
from app.modules.media.pipeline import CONSUMER, PipelineResult, pipeline_for
from tests.conftest import DbApp, make_settings
from tests.integration.s3_support import s3_settings


def media_settings(app: DbApp, bucket: str, **overrides: Any) -> Settings:
    return make_settings(DATABASE_URL=app.db.app_url, **s3_settings(bucket), **overrides)


async def process_uploads(
    app: DbApp,
    bucket: str,
    *,
    storage: StorageProvider | None = None,
    scanner: VirusScanner | None = None,
    settings: Settings | None = None,
) -> dict[str, PipelineResult]:
    """Process every not-yet-processed files.uploaded event (oldest first). Returns {upload_id: result}."""
    settings = settings or media_settings(app, bucket)
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    own_storage = storage is None
    storage = storage or S3StorageProvider(settings)
    scanner = scanner or build_scanner(settings)
    images = ImageProcessor(1, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
    results: dict[str, PipelineResult] = {}
    try:
        async with factory() as session:
            events = (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.topic == Topic.FILES_UPLOADED.value).order_by(OutboxEvent.seq)
                )
            ).all()
            pending = [e for e in events if not await already_processed(session, CONSUMER, e.id)]
        for event in pending:
            pipeline = pipeline_for(
                event.payload["category"],
                session_factory=factory,
                storage=storage,
                scanner=scanner,
                settings=settings,
                images=images,
            )
            results[event.payload["upload_id"]] = await pipeline.run(event.id, uuid.UUID(event.payload["upload_id"]))
    finally:
        images.close()
        if own_storage:
            await storage.close()
        await engine.dispose()
    return results
