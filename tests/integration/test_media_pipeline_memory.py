"""The pipeline hashes + scans a file in ONE streaming pass with bounded memory: processing a 200 MB file must not
need more memory than a 50 MB one (SPEC 2.9 / 3b-2 requirement). Linux only (VmRSS; macOS libmalloc keeps freed
blocks dirty, see test_media_memory.py)."""

from __future__ import annotations

import os
import sys
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.common.ids import uuid7
from app.core.db import build_engine, build_session_factory
from app.core.scanner import MockScanner
from app.core.storage import S3StorageProvider
from app.modules.media.imaging import ImageProcessor
from app.modules.media.pipeline import pipeline_for
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import db_fetch
from tests.integration.media_support import media_settings
from tests.integration.s3_support import s3_client, s3_settings

pytestmark = [
    pytest.mark.db,
    pytest.mark.s3,
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform != "linux", reason="RSS semantics are only meaningful on Linux"),
]
MB = 1024 * 1024
PART = 10 * MB


def _rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return 0.0


@pytest.fixture
async def app(make_db_app: DbAppFactory, s3_bucket: str) -> DbApp:
    return await make_db_app(**s3_settings(s3_bucket))


async def _stored_upload(app: DbApp, bucket: str, size: int) -> uuid.UUID:
    """An UPLOADED video of `size` bytes, written part by part (the test never holds the file in memory)."""
    upload_id = uuid7()
    key = f"video/{datetime.now(UTC):%Y/%m}/{upload_id}"
    async with s3_client() as s3:
        mpu = await s3.create_multipart_upload(Bucket=bucket, Key=key, ContentType="video/mp4")
        parts = []
        for n in range(1, size // PART + 1):
            body = os.urandom(PART)
            if n == 1:
                body = b"\x00\x00\x00\x18ftypmp42" + body[12:]
            etag = (await s3.upload_part(Bucket=bucket, Key=key, UploadId=mpu["UploadId"], PartNumber=n, Body=body))[
                "ETag"
            ]
            parts.append({"PartNumber": n, "ETag": etag})
            del body
        await s3.complete_multipart_upload(
            Bucket=bucket, Key=key, UploadId=mpu["UploadId"], MultipartUpload={"Parts": parts}
        )
    await db_fetch(
        app.db,
        "INSERT INTO file_uploads (id, owner_audience, owner_id, category, state, bucket, object_key, filename, "
        "content_type, size_bytes, part_size, part_count) VALUES ($1, 'admin', $2, 'video', 'UPLOADED', $3, $4, "
        "'v.mp4', 'video/mp4', $5, $6, $7) RETURNING id",
        upload_id,
        uuid.uuid4(),
        bucket,
        key,
        size,
        PART,
        size // PART,
    )
    return upload_id


async def test_hashing_200mb_keeps_memory_flat(app: DbApp, s3_bucket: str) -> None:
    settings = media_settings(app, s3_bucket)
    engine = build_engine(settings)
    storage = S3StorageProvider(settings)
    images = ImageProcessor(1, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
    pipeline = pipeline_for(
        "video",
        session_factory=build_session_factory(engine),
        storage=storage,
        scanner=MockScanner(),
        settings=settings,
        images=images,
    )

    async def peak_while_processing(upload_id: uuid.UUID) -> float:
        peak, stop = [0.0], threading.Event()

        def sample() -> None:
            while not stop.is_set():
                peak[0] = max(peak[0], _rss_mb())
                stop.wait(0.02)

        sampler = threading.Thread(target=sample)
        sampler.start()
        try:
            result = await pipeline.run(uuid7(), upload_id)
        finally:
            stop.set()
            sampler.join()
        assert result.outcome == "ready"
        return peak[0]

    try:
        small, large = await _stored_upload(app, s3_bucket, 50 * MB), await _stored_upload(app, s3_bucket, 200 * MB)
        baseline = _rss_mb()
        peak_small = await peak_while_processing(small)
        peak_large = await peak_while_processing(large)
    finally:
        images.close()
        await storage.close()
        await engine.dispose()
    print(  # noqa: T201 - the measurement is the evidence (run with -s)
        f"\nRSS baseline {baseline:.0f} MB | hashing 50 MB peak {peak_small:.0f} MB | "
        f"hashing 200 MB peak {peak_large:.0f} MB"
    )
    assert peak_large - peak_small < 30  # 4x the file, no extra memory: one chunk at a time
    rows = await db_fetch(app.db, "SELECT content_sha256 FROM file_uploads WHERE id = $1", large)
    assert len(rows[0]["content_sha256"]) == 64
