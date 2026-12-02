"""
PURPOSE:    Integration fixtures shared across modules: `s3_bucket` (a throwaway private bucket per test session on
            SeaweedFS; skipped when unreachable, FAILED when REQUIRE_DB=1). A failed cleanup is a
            BucketCleanupWarning, never a teardown ERROR.
LAYER:      tests
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
import warnings
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

import pytest

from tests.conftest import REQUIRE_DB
from tests.integration.s3_support import PUBLIC_BUCKET, S3_URL, s3_client, s3_reachable


@pytest.fixture(scope="session")
def s3_bucket() -> Iterator[str]:
    """A throwaway private bucket per test session (emptied and deleted afterwards)."""
    if not s3_reachable():
        if REQUIRE_DB:
            pytest.fail(f"S3 not reachable at {S3_URL} (REQUIRE_DB=1)")
        pytest.skip(f"S3 not reachable at {S3_URL} (docker compose up -d s3)")
    name = f"test-media-{uuid.uuid4().hex[:10]}"

    async def create() -> None:
        async with s3_client() as s3:
            await s3.create_bucket(Bucket=name)
            with contextlib.suppress(Exception):  # the shared public bucket may exist already
                await s3.create_bucket(Bucket=PUBLIC_BUCKET)

    async def drop() -> None:
        async with s3_client() as s3:
            for u in (await s3.list_multipart_uploads(Bucket=name)).get("Uploads", []):
                await s3.abort_multipart_upload(Bucket=name, Key=u["Key"], UploadId=u["UploadId"])
            for o in (await s3.list_objects_v2(Bucket=name)).get("Contents", []):
                await s3.delete_object(Bucket=name, Key=o["Key"])
            await s3.delete_bucket(Bucket=name)

    asyncio.run(create())
    try:
        yield name
    finally:
        drop_bucket_quietly(name, drop)


class BucketCleanupWarning(UserWarning):
    """The test bucket could not be removed. Reported as a warning so it never masks the tests' real result."""


def drop_bucket_quietly(name: str, drop: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """
    Teardown never turns a green run red (nor hides a red one behind a teardown ERROR): a failed cleanup, e.g.
    RequestTimeTooSkewed after Docker's VM clock drifted, becomes a warning naming the leftover bucket.
    """
    try:
        asyncio.run(drop())
    except Exception as exc:  # noqa: BLE001 - any cleanup failure is reported, none is raised
        warnings.warn(
            f"could not remove test bucket {name!r} ({type(exc).__name__}: {exc}); delete it by hand. "
            "RequestTimeTooSkewed means Docker's clock drifted: restart Docker Desktop.",
            BucketCleanupWarning,
            stacklevel=1,
        )
