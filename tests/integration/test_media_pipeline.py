"""Post-processing pipeline failure injection on real Postgres + SeaweedFS (Kafka routing exercised through the
consumer template with a capturing publisher; the broker path is in test_outbox_kafka.py)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import struct
import uuid
import zlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from PIL import Image

from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.resilience import CircuitBreaker
from app.core.scanner import EICAR, ClamAvScanner, GuardedScanner, MockScanner, ScannerUnavailableError, ScanVerdict
from app.core.storage import S3StorageProvider, StorageError
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.envelope import EventEnvelope, Header
from app.modules.media.consumers import FileProcessingConsumer
from app.modules.media.imaging import ImageProcessor
from app.modules.media.pipeline import pipeline_for
from app.modules.media.reaper import reap_processing
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin
from tests.integration.media_support import media_settings, process_uploads
from tests.integration.s3_support import s3_client, s3_settings
from tests.integration.test_media import ADMIN, _put_parts, photo, upload_file

pytestmark = [pytest.mark.db, pytest.mark.s3]


@pytest.fixture
async def app(make_db_app: DbAppFactory, s3_bucket: str) -> DbApp:
    return await make_db_app(**s3_settings(s3_bucket))


async def _admin(app: DbApp) -> dict[str, str]:
    await seed_admin(app.db, email="pipe@example.com", roles=["SUPER_ADMIN"])
    return bearer((await login_admin(app.client, email="pipe@example.com"))["access_token"])


async def _row(app: DbApp, upload_id: str) -> Any:
    return (await db_fetch(app.db, "SELECT * FROM file_uploads WHERE id = $1", uuid.UUID(upload_id)))[0]


async def _object_exists(bucket: str, key: str) -> bool:
    async with s3_client() as s3:
        return bool((await s3.list_objects_v2(Bucket=bucket, Prefix=key)).get("Contents"))


def png_bomb(width: int, height: int) -> bytes:
    """A tiny valid-looking PNG whose header claims width x height pixels."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------- outcomes
async def test_duplicate_event_is_processed_once(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    up = await upload_file(app, h, photo(200, 150))
    upload_id = up["init"]["upload"]["id"]
    first = await process_uploads(app, s3_bucket)
    assert first[upload_id].outcome == "ready"
    # redeliver the SAME event (at-least-once): processed_events makes it a no-op
    event_id = (await db_fetch(app.db, "SELECT id FROM outbox_events WHERE topic = $1", Topic.FILES_UPLOADED.value))[0][
        "id"
    ]
    settings = media_settings(app, s3_bucket)
    engine = build_engine(settings)
    try:
        storage = S3StorageProvider(settings)
        images = ImageProcessor(1, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
        again = await pipeline_for(
            "product_image",
            session_factory=build_session_factory(engine),
            storage=storage,
            scanner=MockScanner(),
            settings=settings,
            images=images,
        ).run(event_id, uuid.UUID(upload_id))
        images.close()
        await storage.close()
    finally:
        await engine.dispose()
    assert again.outcome == "skipped"
    processed = await db_fetch(
        app.db, "SELECT count(*) AS n FROM outbox_events WHERE topic = $1", Topic.FILES_PROCESSED.value
    )
    assert processed[0]["n"] == 1  # one files.processed event, not two
    assert (await _row(app, upload_id))["state"] == "READY"


async def test_marker_file_is_rejected_and_deleted(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    # The EICAR test file: ASCII, so it is a valid-looking CSV (passes the signature check) and reaches the scanner.
    up = await upload_file(app, h, EICAR + b"\r\n", category="bulk_csv", filename="m.csv", content_type="text/csv")
    upload_id = up["init"]["upload"]["id"]
    result = (await process_uploads(app, s3_bucket))[upload_id]
    assert (result.outcome, result.reason) == ("rejected", "MALWARE")
    row = await _row(app, upload_id)
    assert row["state"] == "REJECTED" and row["reject_code"] == "MALWARE" and "Eicar" in row["reject_reason"]
    assert not await _object_exists(row["bucket"], row["object_key"])
    event = await db_fetch(app.db, "SELECT payload FROM outbox_events WHERE topic = $1", Topic.FILES_PROCESSED.value)
    assert '"state": "REJECTED"' in event[0]["payload"] and '"reject_code": "MALWARE"' in event[0]["payload"]


@pytest.mark.scan
async def test_marker_file_rejected_by_real_clamav(app: DbApp, s3_bucket: str) -> None:
    """Same marker through the REAL ClamAV adapter. Marked `scan`: deselected in ci.yml, run by clamav.yml with
    REQUIRE_CLAMAV=1 (an unreachable clamd FAILS there); a dev machine without clamd skips."""
    host, port = os.environ.get("CLAMAV_HOST", "localhost"), int(os.environ.get("CLAMAV_PORT", "53310"))
    try:
        socket.create_connection((host, port), timeout=1).close()
    except OSError:
        if os.environ.get("REQUIRE_CLAMAV") == "1":
            pytest.fail(f"clamd not reachable at {host}:{port} (REQUIRE_CLAMAV=1)")
        pytest.skip("clamd not reachable (docker compose --profile scan up -d clamav)")
    h = await _admin(app)
    up = await upload_file(app, h, EICAR, category="bulk_csv", filename="m.csv", content_type="text/csv")
    clean = await upload_file(
        app, h, b"sku,name\nA1,Biryani\n", category="bulk_csv", filename="ok.csv", content_type="text/csv"
    )
    clamav = GuardedScanner(
        ClamAvScanner(host, port), CircuitBreaker("c", failure_threshold=3, reset_after_s=30), timeout_s=30
    )
    results = await process_uploads(app, s3_bucket, scanner=clamav)
    assert results[up["init"]["upload"]["id"]].reason == "MALWARE"
    assert results[clean["init"]["upload"]["id"]].outcome == "ready"
    assert "clamav" in (await _row(app, up["init"]["upload"]["id"]))["reject_reason"]


async def test_corrupt_image_and_bomb_are_rejected_without_retry(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    corrupt = await upload_file(app, h, b"\x89PNG\r\n\x1a\n" + b"not really a png" * 100)
    bomb = await upload_file(app, h, png_bomb(30_000, 30_000), filename="bomb.png")  # 900 MP claimed, ~100 bytes
    results = await process_uploads(app, s3_bucket)  # returns normally: no exception -> no retry tier
    assert results[corrupt["init"]["upload"]["id"]].reason == "CORRUPT_IMAGE"
    assert results[bomb["init"]["upload"]["id"]].reason == "IMAGE_TOO_LARGE"
    for up in (corrupt, bomb):
        row = await _row(app, up["init"]["upload"]["id"])
        assert row["state"] == "REJECTED" and row["derivatives"] == "{}"
        assert not await _object_exists(row["bucket"], row["object_key"])
        assert not await _object_exists(row["bucket"], f"derivatives/{row['id']}/")


async def test_checksum_verified_while_streaming(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    data = b"sku,name,price\n" + b"A1,Biryani,19900\n" * 2000
    good = await app.client.post(
        f"{ADMIN}/uploads",
        headers=h,
        json={
            "category": "bulk_csv",
            "filename": "ok.csv",
            "content_type": "text/csv",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    )
    bad = await app.client.post(
        f"{ADMIN}/uploads",
        headers=h,
        json={
            "category": "bulk_csv",
            "filename": "bad.csv",
            "content_type": "text/csv",
            "size": len(data),
            "sha256": "0" * 64,
        },
    )
    for init in (good.json()["data"], bad.json()["data"]):
        etags = await _put_parts(init["parts"], data, init["upload"]["part_size"])
        await app.client.post(f"{ADMIN}/uploads/{init['upload']['id']}/complete", headers=h, json={"parts": etags})
    results = await process_uploads(app, s3_bucket)
    good_id, bad_id = good.json()["data"]["upload"]["id"], bad.json()["data"]["upload"]["id"]
    assert results[good_id].outcome == "ready" and results[bad_id].reason == "CHECKSUM_MISMATCH"
    assert (await _row(app, good_id))["content_sha256"] == hashlib.sha256(data).hexdigest()


async def test_thumbnails_and_exif_stripped(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    img = Image.new("RGB", (1600, 1000), (200, 100, 50))
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees on display
    exif[0x010F] = "SecretCam"  # Make
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif.tobytes())
    up = await upload_file(app, h, buf.getvalue(), filename="p.jpg", content_type="image/jpeg")
    upload_id = up["init"]["upload"]["id"]
    assert (await process_uploads(app, s3_bucket))[upload_id].outcome == "ready"
    row = await _row(app, upload_id)
    assert (row["image_width"], row["image_height"]) == (1600, 1000)
    async with s3_client() as s3:
        sizes = {}
        for name in ("main", "thumb_800", "thumb_200"):
            body = await (await s3.get_object(Bucket=row["bucket"], Key=f"derivatives/{upload_id}/{name}.webp"))[
                "Body"
            ].read()
            out = Image.open(io.BytesIO(body))
            assert out.format == "WEBP" and not out.info.get("exif") and b"SecretCam" not in body
            sizes[name] = out.size
    assert sizes == {"main": (1000, 1600), "thumb_800": (500, 800), "thumb_200": (125, 200)}  # orientation applied


# ---------------------------------------------------------------- crash, retry, scanner down
class FlakyStorage(S3StorageProvider):
    """Real storage that fails the next N `open_stream` calls with `exc` (or cancels mid-stream)."""

    def __init__(self, settings: Settings, *, fail: int, exc: BaseException) -> None:
        super().__init__(settings)
        self.remaining = fail
        self.exc = exc

    async def open_stream(self, bucket: str, key: str, byte_range: str | None) -> Any:
        stream = await super().open_stream(bucket, key, byte_range)
        if self.remaining <= 0 or stream is None:
            return stream
        self.remaining -= 1
        inner, exc = stream.chunks, self.exc

        async def broken() -> AsyncIterator[bytes]:
            async for chunk in inner:
                yield chunk
                raise exc  # die after the first chunk: mid-pipeline

        stream.chunks = broken()
        return stream


class Capture:
    """Stands in for the producer: captures what the consumer forwards to retry tiers / DLQ."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes | None, bytes | None, list[tuple[str, bytes]]]] = []

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: Any) -> None:
        self.sent.append((topic, value, key, list(headers)))


async def _first_event(app: DbApp, upload_id: str) -> InboundRecord:
    row = (await db_fetch(app.db, "SELECT * FROM outbox_events WHERE aggregate_id = $1 ORDER BY seq", upload_id))[0]
    envelope = EventEnvelope(
        event_id=row["id"],
        event_type=row["event_type"],
        aggregate_type=row["aggregate_type"],
        aggregate_id=row["aggregate_id"],
        producer="test",
        payload=json.loads(row["payload"]),
    )
    return InboundRecord(
        topic=Topic.FILES_UPLOADED.value,
        partition=0,
        offset=1,
        key=envelope.key(),
        value=envelope.to_bytes(),
        headers=list(envelope.headers()),
    )


def _consumer(settings: Settings, publisher: Capture, storage: Any, scanner: Any) -> FileProcessingConsumer:
    images = ImageProcessor(1, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
    return FileProcessingConsumer(
        settings,
        publisher,
        session_factory=build_session_factory(build_engine(settings)),
        storage=storage,
        scanner=scanner,
        images=images,
    )


def _forwarded(sent: tuple[str, bytes | None, bytes | None, list[tuple[str, bytes]]]) -> InboundRecord:
    topic, value, key, headers = sent
    return InboundRecord(topic=topic, partition=0, offset=1, key=key, value=value, headers=list(headers))


async def test_killed_mid_pipeline_then_redelivery_finishes(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    up = await upload_file(app, h, photo(300, 300))
    upload_id = up["init"]["upload"]["id"]
    settings = media_settings(app, s3_bucket)
    storage = FlakyStorage(settings, fail=1, exc=asyncio.CancelledError())  # SIGKILL-like: task torn down
    with pytest.raises(asyncio.CancelledError):
        await process_uploads(app, s3_bucket, storage=storage)
    assert (await _row(app, upload_id))["state"] == "PROCESSING"  # committed claim survives the crash
    # offset was not committed -> the broker redelivers the same event -> the pipeline resumes from PROCESSING
    resumed = await process_uploads(app, s3_bucket, storage=storage)
    await storage.close()
    assert resumed[upload_id].outcome == "ready"
    row = await _row(app, upload_id)
    assert row["state"] == "READY" and row["processing_attempts"] == 1


async def test_transient_storage_error_uses_retry_topic_then_succeeds(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    up = await upload_file(app, h, photo(120, 90))
    upload_id = up["init"]["upload"]["id"]
    settings = media_settings(app, s3_bucket)
    capture = Capture()
    storage = FlakyStorage(settings, fail=1, exc=StorageError())
    consumer = _consumer(settings, capture, storage, MockScanner())
    record = await _first_event(app, upload_id)
    assert await consumer.process(record) == Outcome.RETRY_SCHEDULED
    topic, _, _, headers = capture.sent[0]
    assert topic == f"{Topic.FILES_UPLOADED.value}.retry.5s" and (Header.ATTEMPT.value, b"2") in headers
    assert (await _row(app, upload_id))["state"] == "PROCESSING"
    assert await consumer.process(_forwarded(capture.sent[0])) == Outcome.PROCESSED  # the retry-tier record
    consumer.images.close()
    await storage.close()
    assert (await _row(app, upload_id))["state"] == "READY"


class DownScanner:
    name = "down"

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict:
        raise ScannerUnavailableError("connection refused")


async def test_scanner_down_keeps_processing_then_reaper_fails_it(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    up = await upload_file(
        app, h, b"%PDF-1.7\n" + b"z" * 5000, category="invoice_pdf", filename="i.pdf", content_type="application/pdf"
    )
    upload_id = up["init"]["upload"]["id"]
    settings = media_settings(app, s3_bucket, UPLOAD_PROCESSING_TIMEOUT_S=1, UPLOAD_PROCESSING_MAX_ATTEMPTS=2)
    breaker = CircuitBreaker("scanner-test", failure_threshold=2, reset_after_s=60)
    capture = Capture()
    storage = S3StorageProvider(settings)
    consumer = _consumer(settings, capture, storage, GuardedScanner(DownScanner(), breaker, timeout_s=5))
    record = await _first_event(app, upload_id)
    outcomes = [await consumer.process(record)]
    while outcomes[-1] == Outcome.RETRY_SCHEDULED:  # follow the retry tiers (the delay loops are tested separately)
        outcomes.append(await consumer.process(_forwarded(capture.sent[-1])))
    consumer.images.close()
    await storage.close()
    assert outcomes[-1] == Outcome.DEAD_LETTERED and capture.sent[-1][0].endswith(".dlq")
    assert breaker.state == "open"  # later calls fail fast instead of waiting on a dead scanner
    assert (await _row(app, upload_id))["state"] == "PROCESSING"  # never READY without a verdict

    # reaper: re-queue (attempt 2) ... then FAILED after UPLOAD_PROCESSING_MAX_ATTEMPTS
    engine = build_engine(settings)
    try:
        await asyncio.sleep(1.1)
        async with UnitOfWork(build_session_factory(engine)) as uow:
            first = await reap_processing(uow, settings)
        await asyncio.sleep(1.1)
        async with UnitOfWork(build_session_factory(engine)) as uow:
            second = await reap_processing(uow, settings)
    finally:
        await engine.dispose()
    assert (first.requeued, first.failed, second.requeued, second.failed) == (1, 0, 0, 1)
    row = await _row(app, upload_id)
    assert row["state"] == "FAILED" and row["reject_code"] == "PROCESSING_TIMEOUT"
    requeue = await db_fetch(
        app.db, "SELECT payload FROM outbox_events WHERE topic = $1 ORDER BY seq", Topic.FILES_UPLOADED.value
    )
    assert len(requeue) == 2 and '"reason": "requeued"' in requeue[1]["payload"]
