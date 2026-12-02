"""
PURPOSE:    Request/response schemas for uploads (both surfaces) + converters from domain objects.
LAYER:      modules / media (API contract)
DEPENDS ON: pydantic, modules.media (facade, proxy results)
USED BY:    modules.media.router_admin, modules.media.router_customer
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.common.static_data.upload_rules import MAX_UPLOAD_BYTES, UploadCategory
from app.modules.media.facade import InitResult, PartUrl, ResumeInfo
from app.modules.media.models import FileUpload


class UploadInitRequest(BaseModel):
    """Declare the file you are about to upload."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"category": "product_image", "filename": "biryani.jpg", "content_type": "image/jpeg", "size": 734003}
            ]
        },
    )

    category: UploadCategory
    filename: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    content_type: Annotated[str, StringConstraints(to_lower=True, max_length=100)]
    size: int = Field(gt=0, le=MAX_UPLOAD_BYTES, description="Exact size in bytes")
    sha256: Annotated[str, StringConstraints(to_lower=True, pattern=r"^[0-9a-fA-F]{64}$")] | None = Field(
        default=None, description="Optional; verified by post-processing (3b-2)"
    )


class CompletedPart(BaseModel):
    """A part you uploaded and the ETag S3 returned for it."""

    model_config = ConfigDict(extra="forbid")

    part_number: int = Field(ge=1, le=10_000)
    etag: Annotated[str, StringConstraints(min_length=1, max_length=80)]


class UploadCompleteRequest(BaseModel):
    """Every part, with its ETag (order does not matter)."""

    model_config = ConfigDict(extra="forbid")

    parts: list[CompletedPart] = Field(min_length=1, max_length=10_000)


class UploadOut(BaseModel):
    """An upload (never the S3 key or bucket)."""

    id: uuid.UUID
    category: str
    state: str = Field(description="INITIATED | UPLOADED | PROCESSING | READY | REJECTED | FAILED | ABORTED | EXPIRED")
    filename: str
    content_type: str
    size_bytes: int
    part_size: int
    part_count: int
    via_stream: bool
    reject_code: str | None = Field(
        default=None,
        description="Why the file was REJECTED / FAILED: SIZE_MISMATCH, SIGNATURE_MISMATCH, CHECKSUM_MISMATCH, "
        "MALWARE, CORRUPT_IMAGE, IMAGE_TOO_LARGE, IMAGE_TIMEOUT, OBJECT_MISSING, TOO_LARGE, PROCESSING_TIMEOUT",
        examples=["SIGNATURE_MISMATCH"],
    )
    reject_reason: str | None
    created_at: datetime
    uploaded_at: datetime | None


class PartUrlOut(BaseModel):
    """PUT exactly `size` bytes to `url`, keep the `ETag` response header."""

    part_number: int
    size: int
    url: str


class UploadInitOut(BaseModel):
    """A new upload with one presigned URL per part."""

    upload: UploadOut
    parts: list[PartUrlOut]
    urls_expire_at: datetime


class UploadedPartOut(BaseModel):
    """A part S3 already has."""

    part_number: int
    size: int
    etag: str


class UploadResumeOut(BaseModel):
    """Resume: what is done and fresh URLs for what is missing."""

    upload: UploadOut
    uploaded: list[UploadedPartOut]
    missing: list[PartUrlOut]
    urls_expire_at: datetime


class DownloadLinkOut(BaseModel):
    """Short-lived download URL (attachment)."""

    url: str
    expires_at: datetime


class UploadPageOut(BaseModel):
    """Keyset page."""

    items: list[UploadOut]
    next_before_id: uuid.UUID | None


def upload_out(u: FileUpload) -> dict[str, Any]:
    return UploadOut(
        id=u.id,
        category=u.category,
        state=u.state,
        filename=u.filename,
        content_type=u.content_type,
        size_bytes=u.size_bytes,
        part_size=u.part_size,
        part_count=u.part_count,
        via_stream=u.via_stream,
        reject_code=u.reject_code,
        reject_reason=u.reject_reason,
        created_at=u.created_at,
        uploaded_at=u.uploaded_at,
    ).model_dump(mode="json")


def _parts(parts: list[PartUrl]) -> list[dict[str, Any]]:
    return [PartUrlOut(part_number=p.part_number, size=p.size, url=p.url).model_dump() for p in parts]


def init_out(r: InitResult) -> dict[str, Any]:
    return {"upload": upload_out(r.upload), "parts": _parts(r.parts), "urls_expire_at": r.urls_expire_at.isoformat()}


def resume_out(r: ResumeInfo) -> dict[str, Any]:
    return {
        "upload": upload_out(r.upload),
        "uploaded": [{"part_number": n, "size": s, "etag": e} for n, s, e in r.uploaded],
        "missing": _parts(r.missing),
        "urls_expire_at": r.urls_expire_at.isoformat(),
    }
