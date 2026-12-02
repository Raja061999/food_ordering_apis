"""
PURPOSE:    Object storage behind one interface: StorageProvider (what the app needs) and S3StorageProvider (the
            aioboto3 Adapter). Works with AWS S3 and S3-compatible stores (SeaweedFS locally, ADR 0004).
LAYER:      core (infrastructure adapter)
DEPENDS ON: aioboto3 / botocore, core.config, core.exceptions
USED BY:    core.container (one provider per process), modules.media (FileUploadFacade, ProtectedStorageProxy,
            cleanup), api.health (readiness), scripts/s3_setup.py

RULE: nothing outside this module imports boto. Vendor errors are mapped to StorageError (503) or to the specific
      conditions callers branch on (NoSuchUpload -> UploadGoneError, missing object -> None).
SAFETY: credentials come from settings (dev) or the default AWS chain (prod: IAM role); never logged.
PERF:   one aiobotocore client per process (connection pool S3_MAX_POOL_CONNECTIONS), opened lazily on first use so
        AppContainer.create() stays I/O-free; presigning is local CPU work (no network).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import aioboto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.common.static_data.error_codes import ErrorCode
from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.logging import get_logger

if TYPE_CHECKING:
    from types_aiobotocore_s3 import S3Client
    from types_aiobotocore_s3.type_defs import ObjectIdentifierTypeDef

log = get_logger()


class StorageError(AppError):
    """Object storage unavailable or failed (503); the vendor message is logged, never returned."""

    code = ErrorCode.STORAGE_UNAVAILABLE


class UploadGoneError(Exception):
    """The multipart upload id no longer exists on the store (completed, aborted or expired)."""


class InvalidPartsError(Exception):
    """CompleteMultipartUpload rejected the part list (wrong/missing ETag, part too small, bad order)."""


@dataclass(frozen=True, slots=True)
class PartInfo:
    """One uploaded part as the store sees it."""

    part_number: int
    size: int
    etag: str


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    """HEAD of an object."""

    size: int
    etag: str
    content_type: str | None


@dataclass(frozen=True, slots=True)
class PendingMultipart:
    """An in-progress multipart upload (for stale-upload cleanup)."""

    key: str
    upload_id: str
    initiated: datetime


@dataclass(slots=True)
class ObjectStream:
    """A (possibly ranged) object body as an async byte iterator."""

    chunks: AsyncIterator[bytes]
    size: int  # bytes in THIS response
    total_size: int
    content_range: str | None
    content_type: str | None
    etag: str


class StorageProvider(Protocol):
    """What the application needs from object storage (bucket chosen per call: private or public)."""

    async def create_multipart(self, bucket: str, key: str, content_type: str) -> str: ...
    async def presign_part(
        self, bucket: str, key: str, upload_id: str, part_number: int, size: int, ttl_s: int
    ) -> str: ...
    async def upload_part(self, bucket: str, key: str, upload_id: str, part_number: int, body: bytes) -> str: ...
    async def list_parts(self, bucket: str, key: str, upload_id: str) -> list[PartInfo]: ...
    async def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]) -> None: ...
    async def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None: ...
    async def list_multipart(self, bucket: str) -> list[PendingMultipart]: ...
    async def head(self, bucket: str, key: str) -> ObjectInfo | None: ...
    async def read_range(self, bucket: str, key: str, start: int, end: int) -> bytes: ...
    async def open_stream(self, bucket: str, key: str, byte_range: str | None) -> ObjectStream | None: ...
    async def presign_get(self, bucket: str, key: str, ttl_s: int, filename: str, content_type: str) -> str: ...
    async def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str, content_type: str) -> None: ...
    async def put(self, bucket: str, key: str, body: bytes, content_type: str) -> None: ...
    async def delete(self, bucket: str, key: str) -> None: ...
    async def delete_prefix(self, bucket: str, prefix: str) -> int: ...
    async def ping(self, bucket: str) -> None: ...
    async def close(self) -> None: ...


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


class S3StorageProvider:
    """
    PATTERN: Adapter. Translates the app's StorageProvider calls into aioboto3 / S3 API calls and S3 errors into
        our error types.

    WHY: the upload flow, cleanup job and download proxy must not know about boto sessions, paginators, botocore
        error codes or presigning details; swapping AWS S3 for SeaweedFS (dev) or another provider is config-only,
        and tests can substitute a fake StorageProvider.

    HOW TO EXTEND: add a method to StorageProvider and implement it here, mapping vendor errors through `_call`.

    USED BY: AppContainer.storage -> modules.media (FileUploadFacade, ProtectedStorageProxy, cleanup), health.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stack: AsyncExitStack | None = None
        self._client: S3Client | None = None
        self._signer: S3Client | None = None  # same credentials, PUBLIC endpoint: URLs the client can reach
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ lifecycle
    def _client_kwargs(self, endpoint: str | None) -> dict[str, Any]:
        s = self.settings
        kwargs: dict[str, Any] = {
            "region_name": s.S3_REGION,
            "endpoint_url": endpoint,
            "config": Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if s.S3_FORCE_PATH_STYLE else "auto"},
                connect_timeout=s.S3_CONNECT_TIMEOUT_S,
                read_timeout=s.S3_READ_TIMEOUT_S,
                max_pool_connections=s.S3_MAX_POOL_CONNECTIONS,
                retries={"max_attempts": 3, "mode": "standard"},  # jittered retries on throttling / 5xx
                # Checksums only where S3 requires them: the default ("when_supported") adds a CRC32 pass + headers
                # to every UploadPart (extra CPU/copies in the streamed fallback; some S3-compatibles reject them).
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        }
        if s.S3_ACCESS_KEY_ID and s.S3_SECRET_ACCESS_KEY:
            kwargs["aws_access_key_id"] = s.S3_ACCESS_KEY_ID
            kwargs["aws_secret_access_key"] = s.S3_SECRET_ACCESS_KEY.get_secret_value()
        return kwargs

    async def _clients(self) -> tuple[S3Client, S3Client]:
        if self._client is None or self._signer is None:
            async with self._lock:
                if self._client is None or self._signer is None:
                    stack = AsyncExitStack()
                    session = aioboto3.Session()
                    self._client = await stack.enter_async_context(
                        session.client("s3", **self._client_kwargs(self.settings.S3_ENDPOINT_URL))
                    )
                    self._signer = await stack.enter_async_context(
                        session.client("s3", **self._client_kwargs(self.settings.s3_public_endpoint))
                    )
                    self._stack = stack
        if self._client is None or self._signer is None:
            raise StorageError()
        return self._client, self._signer

    async def close(self) -> None:
        """Release the connection pools (lifespan shutdown)."""
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = self._client = self._signer = None

    async def _s3(self) -> S3Client:
        return (await self._clients())[0]

    @staticmethod
    def _fail(op: str, exc: Exception) -> StorageError:
        detail = _code(exc) if isinstance(exc, ClientError) else type(exc).__name__
        log.error("storage.error", op=op, error=detail)
        return StorageError()

    # ------------------------------------------------------------ multipart
    async def create_multipart(self, bucket: str, key: str, content_type: str) -> str:
        try:
            resp = await (await self._s3()).create_multipart_upload(Bucket=bucket, Key=key, ContentType=content_type)
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("create_multipart", exc) from exc
        return resp["UploadId"]

    async def presign_part(self, bucket: str, key: str, upload_id: str, part_number: int, size: int, ttl_s: int) -> str:
        """
        SAFETY: Content-Length is a SIGNED header, so the URL accepts exactly `size` bytes (anything else: 403).
        A client therefore cannot upload more than it declared at init.
        """
        _, signer = await self._clients()
        return await signer.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": bucket,
                "Key": key,
                "UploadId": upload_id,
                "PartNumber": part_number,
                "ContentLength": size,
            },
            ExpiresIn=ttl_s,
        )

    async def upload_part(self, bucket: str, key: str, upload_id: str, part_number: int, body: bytes) -> str:
        try:
            resp = await (await self._s3()).upload_part(
                Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=part_number, Body=body
            )
        except ClientError as exc:
            if _code(exc) == "NoSuchUpload":
                raise UploadGoneError from exc
            raise self._fail("upload_part", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("upload_part", exc) from exc
        return resp["ETag"]

    async def list_parts(self, bucket: str, key: str, upload_id: str) -> list[PartInfo]:
        parts: list[PartInfo] = []
        marker = 0
        try:
            s3 = await self._s3()
            while True:
                resp = await s3.list_parts(Bucket=bucket, Key=key, UploadId=upload_id, PartNumberMarker=marker)
                parts += [PartInfo(p["PartNumber"], p["Size"], p["ETag"]) for p in resp.get("Parts", [])]
                if not resp.get("IsTruncated"):
                    return parts
                marker = int(resp["NextPartNumberMarker"])
        except ClientError as exc:
            if _code(exc) == "NoSuchUpload":
                raise UploadGoneError from exc
            raise self._fail("list_parts", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("list_parts", exc) from exc

    async def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]) -> None:
        try:
            await (await self._s3()).complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": [{"PartNumber": n, "ETag": etag} for n, etag in parts]},
            )
        except ClientError as exc:
            code = _code(exc)
            if code == "NoSuchUpload":
                raise UploadGoneError from exc
            if code in {"InvalidPart", "InvalidPartOrder", "EntityTooSmall"}:
                raise InvalidPartsError(code) from exc
            raise self._fail("complete_multipart", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("complete_multipart", exc) from exc

    async def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        """Idempotent: an upload that is already gone counts as aborted."""
        try:
            await (await self._s3()).abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except ClientError as exc:
            if _code(exc) != "NoSuchUpload":
                raise self._fail("abort_multipart", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("abort_multipart", exc) from exc

    async def list_multipart(self, bucket: str) -> list[PendingMultipart]:
        out: list[PendingMultipart] = []
        try:
            paginator = (await self._s3()).get_paginator("list_multipart_uploads")
            async for page in paginator.paginate(Bucket=bucket):
                out += [PendingMultipart(u["Key"], u["UploadId"], u["Initiated"]) for u in page.get("Uploads", [])]
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("list_multipart", exc) from exc
        return out

    # ------------------------------------------------------------ objects
    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        try:
            resp = await (await self._s3()).head_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            if _code(exc) in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise self._fail("head", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("head", exc) from exc
        return ObjectInfo(int(resp["ContentLength"]), resp["ETag"], resp.get("ContentType"))

    async def read_range(self, bucket: str, key: str, start: int, end: int) -> bytes:
        """Bytes [start, end] inclusive (a ranged GET: magic-byte checks never download the whole object)."""
        try:
            resp = await (await self._s3()).get_object(Bucket=bucket, Key=key, Range=f"bytes={start}-{end}")
            async with resp["Body"] as body:
                return await body.read()
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("read_range", exc) from exc

    async def open_stream(self, bucket: str, key: str, byte_range: str | None) -> ObjectStream | None:
        """Streamed (optionally ranged) GET; None if the object does not exist. The caller must drain `chunks`."""
        try:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Key": key}
            if byte_range:
                kwargs["Range"] = byte_range
            resp = await (await self._s3()).get_object(**kwargs)
        except ClientError as exc:
            if _code(exc) in {"NoSuchKey", "404"}:
                return None
            if _code(exc) == "InvalidRange":
                raise RangeNotSatisfiableError from exc
            raise self._fail("open_stream", exc) from exc
        except BotoCoreError as exc:
            raise self._fail("open_stream", exc) from exc
        content_range = resp.get("ContentRange")
        total = int(content_range.rsplit("/", 1)[1]) if content_range else int(resp["ContentLength"])

        async def chunks() -> AsyncIterator[bytes]:
            body = resp["Body"]  # aiobotocore StreamingBody (its `async with` yields the raw aiohttp response)
            try:
                async for chunk in body.iter_chunks(64 * 1024):
                    yield chunk
            finally:
                body.close()  # also on client disconnect: the pooled connection is released, never leaked

        return ObjectStream(
            chunks(), int(resp["ContentLength"]), total, content_range, resp.get("ContentType"), resp["ETag"]
        )

    async def presign_get(self, bucket: str, key: str, ttl_s: int, filename: str, content_type: str) -> str:
        """Short-lived download URL; forces `attachment` with the (sanitized) display filename."""
        _, signer = await self._clients()
        return await signer.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket,
                "Key": key,
                "ResponseContentDisposition": f'attachment; filename="{filename}"',
                "ResponseContentType": content_type,
            },
            ExpiresIn=ttl_s,
        )

    async def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str, content_type: str) -> None:
        """Server-side copy (no bytes through the API), e.g. private upload -> public product image."""
        try:
            await (await self._s3()).copy_object(
                Bucket=dst_bucket,
                Key=dst_key,
                CopySource={"Bucket": src_bucket, "Key": src_key},
                ContentType=content_type,
                MetadataDirective="REPLACE",
                CacheControl="public, max-age=31536000, immutable",
            )
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("copy", exc) from exc

    async def put(self, bucket: str, key: str, body: bytes, content_type: str) -> None:
        """Small object PUT (generated derivatives; never user uploads, those use multipart)."""
        try:
            await (await self._s3()).put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("put", exc) from exc

    async def delete(self, bucket: str, key: str) -> None:
        try:
            await (await self._s3()).delete_object(Bucket=bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("delete", exc) from exc

    async def delete_prefix(self, bucket: str, prefix: str) -> int:
        """
        Delete every object under `prefix` (batches of 1000 via DeleteObjects); returns how many.
        SAFETY: refuses an empty or root-level prefix, so a bug can never wipe a bucket.
        """
        if prefix.count("/") < 2 or not prefix.endswith("/"):
            raise ValueError(f"refusing to delete a broad prefix: {prefix!r}")
        deleted = 0
        try:
            s3 = await self._s3()
            paginator = s3.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                keys: list[ObjectIdentifierTypeDef] = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:
                    await s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
                    deleted += len(keys)
        except (ClientError, BotoCoreError) as exc:
            raise self._fail("delete_prefix", exc) from exc
        return deleted

    async def ping(self, bucket: str) -> None:
        """Readiness probe: HEAD the private bucket."""
        await (await self._s3()).head_bucket(Bucket=bucket)


class RangeNotSatisfiableError(Exception):
    """Requested byte range is outside the object (416)."""
