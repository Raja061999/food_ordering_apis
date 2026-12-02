"""
PURPOSE:    Admin upload endpoints under /api/v1/admin/uploads: presigned multipart (init / resume / complete /
            abort), server-streamed fallback, list / get, download URL, ranged content proxy.
LAYER:      modules / media (HTTP)
DEPENDS ON: modules.media (facade, proxy, schemas), modules.rbac.dependencies
USED BY:    app.api.admin_app

RULE: every route needs `media:manage`. Writes act on the caller's own uploads; reads (get, list, download) may see
      any admin-surface upload (media library), customer uploads are never visible here.
"""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import StreamingResponse

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.upload_rules import UploadCategory
from app.core.exceptions import AppError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.storage import RangeNotSatisfiableError
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.media.access import ReadPolicy
from app.modules.media.facade import FileUploadFacade
from app.modules.media.proxy import ProtectedStorageProxy, served_object
from app.modules.media.schemas import (
    DownloadLinkOut,
    UploadCompleteRequest,
    UploadInitOut,
    UploadInitRequest,
    UploadOut,
    UploadPageOut,
    UploadResumeOut,
    init_out,
    resume_out,
    upload_out,
)
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/uploads", tags=["Admin - Media"])
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED, E.NOT_FOUND)
WRITE = (*READ, E.VALIDATION_ERROR, E.STORAGE_UNAVAILABLE)
WHO = "Staff with `media:manage`"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


class RangeNotSatisfiableHTTPError(AppError):
    code = E.RANGE_NOT_SATISFIABLE


def facade(request: Request, uow: UnitOfWork) -> FileUploadFacade:
    c = request.state.container
    return FileUploadFacade(uow, c.storage, c.settings)


def proxy(request: Request, uow: UnitOfWork) -> ProtectedStorageProxy:
    c = request.state.container
    return ProtectedStorageProxy(uow, c.storage, c.settings)


FLOW = (
    "1. `POST /uploads` -> one presigned URL per 10 MB part (valid 15 min).\n"
    "2. `PUT` each part's bytes to its URL (exactly `size` bytes: the length is signed), in parallel; keep each "
    "response's `ETag` header.\n"
    "3. `POST /uploads/{id}/complete` with every `{part_number, etag}`.\n"
    "Lost URLs / crashed client: `GET /uploads/{id}/parts` lists what S3 has and re-signs the rest."
)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Start an upload (presigned multipart)",
    description=describe(
        "Validates the declared file and opens an S3 multipart upload.\n\n" + FLOW,
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Admin categories: product_image (jpg/png/webp, 10 MB), kyc_document (pdf/jpg/png, 25 MB), "
        "invoice_pdf (25 MB), bulk_csv (200 MB), video (mp4/webm, 200 MB). Extension, content type and size must "
        "all match the category (422 UPLOAD_NOT_ALLOWED). The filename is display-only: it never becomes the key.",
        side_effects="S3 CreateMultipartUpload; `file_uploads` row (INITIATED).",
    ),
    operation_id="admin_uploads_init",
    response_model=Envelope[UploadInitOut],
    responses=responses_for(*WRITE, E.UPLOAD_NOT_ALLOWED),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def init_upload(body: UploadInitRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Init."""
    result = await facade(request, uow).init(
        access.principal,
        category=body.category,
        filename=body.filename,
        content_type=body.content_type,
        size=body.size,
        sha256=body.sha256,
    )
    return ok(init_out(result), message="Upload started")


@router.get(
    "",
    summary="List uploads (media library)",
    description=describe(
        "Admin-surface uploads, newest first, keyset (`before_id`).", who=WHO, permission=Perm.MEDIA_MANAGE
    ),
    operation_id="admin_uploads_list",
    response_model=Envelope[UploadPageOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def list_uploads(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    category: Annotated[UploadCategory | None, Query()] = None,
    mine: Annotated[bool, Query(description="Only my uploads")] = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[uuid.UUID | None, Query()] = None,
) -> dict[str, Any]:
    """List."""
    items = await facade(request, uow).list_uploads(
        access.principal,
        any_owner=not mine,
        category=category,
        limit=limit,
        before_id=before_id,
        policy=ReadPolicy.for_admin(access.permissions),
    )
    return ok(
        {"items": [upload_out(u) for u in items], "next_before_id": str(items[-1].id) if len(items) == limit else None}
    )


@router.get(
    "/{upload_id}",
    summary="Get an upload",
    description=describe("State, size, parts.", who=WHO, permission=Perm.MEDIA_MANAGE),
    operation_id="admin_uploads_get",
    response_model=Envelope[UploadOut],
    responses=responses_for(*READ),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def get_upload(upload_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get."""
    return ok(
        upload_out(
            await facade(request, uow).get(
                access.principal, upload_id, any_owner=True, policy=ReadPolicy.for_admin(access.permissions)
            )
        )
    )


@router.get(
    "/{upload_id}/parts",
    summary="Resume: uploaded parts + fresh URLs for the rest",
    description=describe(
        "For an INITIATED upload: lists parts S3 already has (`ListParts`) and presigns URLs for the missing ones.",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Own uploads only; 409 UPLOAD_STATE_CONFLICT once completed/aborted/expired or for streamed uploads.",
    ),
    operation_id="admin_uploads_parts",
    response_model=Envelope[UploadResumeOut],
    responses=responses_for(*READ, E.UPLOAD_STATE_CONFLICT, E.STORAGE_UNAVAILABLE),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def resume_upload(upload_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Resume."""
    return ok(resume_out(await facade(request, uow).resume(access.principal, upload_id)))


@router.post(
    "/{upload_id}/complete",
    summary="Complete an upload",
    description=describe(
        "Assembles the parts (S3 checks every ETag), verifies the size (HEAD) and the content (first 4 KB vs the "
        "declared type, e.g. a PNG must start with the PNG signature).",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Own uploads only. Parts 1..part_count exactly once (422 UPLOAD_INCOMPLETE, still resumable). A "
        "failed check deletes the object and sets REJECTED (422 UPLOAD_REJECTED). Idempotent once UPLOADED.",
        side_effects="state UPLOADED + a `files.uploaded` outbox event in the same transaction; the media worker "
        "then hashes, scans and post-processes it (PROCESSING -> READY, or REJECTED with a reason code). Poll "
        "`GET /uploads/{id}` for READY before downloading or attaching it.",
    ),
    operation_id="admin_uploads_complete",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_INCOMPLETE, E.UPLOAD_REJECTED, E.UPLOAD_STATE_CONFLICT),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def complete_upload(
    upload_id: uuid.UUID, body: UploadCompleteRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Complete."""
    upload = await facade(request, uow).complete(
        access.principal, upload_id, [(p.part_number, p.etag) for p in body.parts]
    )
    return ok(upload_out(upload), message="Upload completed")


@router.post(
    "/{upload_id}/abort",
    summary="Abort an upload",
    description=describe(
        "Cancels an INITIATED upload and frees its parts on S3.",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Own uploads only; idempotent.",
    ),
    operation_id="admin_uploads_abort",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_STATE_CONFLICT),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def abort_upload(upload_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Abort."""
    return ok(upload_out(await facade(request, uow).abort(access.principal, upload_id)), message="Upload aborted")


@router.post(
    "/stream",
    status_code=status.HTTP_201_CREATED,
    summary="Upload through the API (streamed fallback)",
    description=describe(
        "For clients that cannot PUT to S3 directly. Send the raw file as the request body (`Content-Type` = the "
        "file's type); it is streamed to S3 in 10 MB parts, never buffered whole and never written to disk.",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Same category rules as `POST /uploads`. The byte count is enforced while reading (413 as soon as "
        "the category limit is crossed); a `Content-Length` that disagrees with the body is rejected. Client "
        "disconnect aborts the S3 upload.",
        notes="**Memory:** at most (`UPLOAD_STREAM_MAX_INFLIGHT_PARTS` + 1) x 10 MB per request.",
    ),
    operation_id="admin_uploads_stream",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_NOT_ALLOWED, E.PAYLOAD_TOO_LARGE, E.UPLOAD_REJECTED),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def stream_upload(
    request: Request,
    uow: Uow,
    category: Annotated[UploadCategory, Query()],
    filename: Annotated[str, Query(min_length=1, max_length=255)],
    content_type: Annotated[str, Header()],
    access: AdminAccess,  # after the required params: @require_permissions gives it a default
    content_length: Annotated[int | None, Header()] = None,
) -> dict[str, Any]:
    """Streamed upload."""
    upload = await facade(request, uow).stream_upload(
        access.principal,
        category=category,
        filename=filename,
        content_type=content_type.split(";")[0].strip().lower(),
        declared_size=content_length,
        body=request.stream(),
    )
    return ok(upload_out(upload), message="Upload completed")


@router.get(
    "/{upload_id}/download-url",
    summary="Short-lived download URL",
    description=describe(
        "Presigned GET (5 min, `Content-Disposition: attachment`) for a READY (scanned) file.",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="Admin-surface uploads only; 409 UPLOAD_NOT_READY until READY (never for an unscanned file). Sensitive "
        "categories "
        "(kyc_document) also need `kyc:read` (403 otherwise; `media:manage` does not imply it), and every download "
        "is written to the audit log (`upload.download`).",
    ),
    operation_id="admin_uploads_download_url",
    response_model=Envelope[DownloadLinkOut],
    responses=responses_for(*READ, E.UPLOAD_NOT_READY),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def download_url(upload_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Download URL."""
    link = await proxy(request, uow).download_link(
        access.principal, upload_id, any_owner=True, policy=ReadPolicy.for_admin(access.permissions)
    )
    return ok({"url": link.url, "expires_at": link.expires_at.isoformat()})


@router.get(
    "/{upload_id}/content",
    summary="Download through the API (HTTP Range)",
    description=describe(
        "Streams the file through the API with `Range` support (`bytes=0-1023`, `bytes=1000-`, `bytes=-500`): "
        "206 + `Content-Range`, `Accept-Ranges: bytes`. For admin exports and clients that cannot reach S3.",
        who=WHO,
        permission=Perm.MEDIA_MANAGE,
        rules="One range per request; malformed range -> full body; unsatisfiable -> 416. Sensitive categories need "
        "`kyc:read` and are audited.",
    ),
    operation_id="admin_uploads_content",
    responses=responses_for(*READ, E.UPLOAD_NOT_READY, E.RANGE_NOT_SATISFIABLE),
)
@require_permissions(Perm.MEDIA_MANAGE)
async def content(
    upload_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    range_: Annotated[str | None, Header(alias="Range")] = None,
) -> StreamingResponse:
    """Ranged download."""
    byte_range = range_ if range_ and _RANGE.match(range_.strip()) and range_.strip() != "bytes=-" else None
    try:
        upload, body = await proxy(request, uow).open(
            access.principal, upload_id, byte_range, any_owner=True, policy=ReadPolicy.for_admin(access.permissions)
        )
    except RangeNotSatisfiableError as exc:
        raise RangeNotSatisfiableHTTPError(headers={"Content-Range": "bytes */*"}) from exc
    served = served_object(upload)  # 9c-3: a delivery photo is its clean WebP copy, named as such
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(body.size),
        "Content-Disposition": f'attachment; filename="{served.filename}"',
        "ETag": body.etag,
        "Cache-Control": "private, no-store",
        # GZip middleware skips responses that declare an encoding: Range offsets must refer to the raw bytes.
        "Content-Encoding": "identity",
    }
    if body.content_range:
        headers["Content-Range"] = body.content_range
    return StreamingResponse(
        body.chunks, status_code=206 if body.content_range else 200, media_type=served.content_type, headers=headers
    )
