"""
PURPOSE:    Customer upload endpoints under /api/v1/customer/uploads (ticket attachments): presigned multipart,
            streamed fallback, own uploads only, download URL.
LAYER:      modules / media (HTTP)
DEPENDS ON: modules.media (facade, proxy, schemas), modules.auth.dependencies
USED BY:    app.api.customer_app

RULE: a customer sees and acts on ONLY their own uploads; anyone else's id is 404.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, status

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.upload_rules import UploadCategory
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, get_request_uow
from app.modules.media.router_admin import FLOW, facade, proxy
from app.modules.media.schemas import (
    DownloadLinkOut,
    UploadCompleteRequest,
    UploadInitOut,
    UploadInitRequest,
    UploadOut,
    UploadResumeOut,
    init_out,
    resume_out,
    upload_out,
)

router = APIRouter(prefix="/uploads", tags=["Customer - Uploads"])
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE, E.RATE_LIMITED)
WRITE = (*AUTH, E.VALIDATION_ERROR, E.NOT_FOUND, E.STORAGE_UNAVAILABLE)
WHO = "A logged-in customer (own uploads only)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Start an upload (presigned multipart)",
    description=describe(
        "Attach a file to a support ticket.\n\n" + FLOW,
        who=WHO,
        rules="Category `ticket_attachment`: pdf/jpg/png up to 25 MB (422 UPLOAD_NOT_ALLOWED otherwise).",
    ),
    operation_id="customer_uploads_init",
    response_model=Envelope[UploadInitOut],
    responses=responses_for(*WRITE, E.UPLOAD_NOT_ALLOWED),
)
async def init_upload(body: UploadInitRequest, request: Request, uow: Uow, me: CurrentCustomer) -> dict[str, Any]:
    """Init."""
    result = await facade(request, uow).init(
        me,
        category=body.category,
        filename=body.filename,
        content_type=body.content_type,
        size=body.size,
        sha256=body.sha256,
    )
    return ok(init_out(result), message="Upload started")


@router.get(
    "/{upload_id}",
    summary="Get my upload",
    description=describe("State of one of my uploads.", who=WHO),
    operation_id="customer_uploads_get",
    response_model=Envelope[UploadOut],
    responses=responses_for(*AUTH, E.NOT_FOUND),
)
async def get_upload(upload_id: uuid.UUID, request: Request, uow: Uow, me: CurrentCustomer) -> dict[str, Any]:
    """Get."""
    return ok(upload_out(await facade(request, uow).get(me, upload_id)))


@router.get(
    "/{upload_id}/parts",
    summary="Resume an upload",
    description=describe("Uploaded parts + fresh URLs for the missing ones.", who=WHO),
    operation_id="customer_uploads_parts",
    response_model=Envelope[UploadResumeOut],
    responses=responses_for(*WRITE, E.UPLOAD_STATE_CONFLICT),
)
async def resume_upload(upload_id: uuid.UUID, request: Request, uow: Uow, me: CurrentCustomer) -> dict[str, Any]:
    """Resume."""
    return ok(resume_out(await facade(request, uow).resume(me, upload_id)))


@router.post(
    "/{upload_id}/complete",
    summary="Complete an upload",
    description=describe(
        "Assembles and verifies the file (size + content type signature).",
        who=WHO,
        rules="422 UPLOAD_INCOMPLETE (resumable), 422 UPLOAD_REJECTED (file deleted). Idempotent once UPLOADED.",
    ),
    operation_id="customer_uploads_complete",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_INCOMPLETE, E.UPLOAD_REJECTED, E.UPLOAD_STATE_CONFLICT),
)
async def complete_upload(
    upload_id: uuid.UUID, body: UploadCompleteRequest, request: Request, uow: Uow, me: CurrentCustomer
) -> dict[str, Any]:
    """Complete."""
    upload = await facade(request, uow).complete(me, upload_id, [(p.part_number, p.etag) for p in body.parts])
    return ok(upload_out(upload), message="Upload completed")


@router.post(
    "/{upload_id}/abort",
    summary="Abort an upload",
    description=describe("Cancels an unfinished upload.", who=WHO, rules="Idempotent."),
    operation_id="customer_uploads_abort",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_STATE_CONFLICT),
)
async def abort_upload(upload_id: uuid.UUID, request: Request, uow: Uow, me: CurrentCustomer) -> dict[str, Any]:
    """Abort."""
    return ok(upload_out(await facade(request, uow).abort(me, upload_id)), message="Upload aborted")


@router.post(
    "/stream",
    status_code=status.HTTP_201_CREATED,
    summary="Upload through the API (streamed fallback)",
    description=describe(
        "Raw file as the request body (`Content-Type` = the file's type), streamed to storage in parts.",
        who=WHO,
        rules="Same rules as `POST /uploads`; 413 as soon as the limit is crossed.",
    ),
    operation_id="customer_uploads_stream",
    response_model=Envelope[UploadOut],
    responses=responses_for(*WRITE, E.UPLOAD_NOT_ALLOWED, E.PAYLOAD_TOO_LARGE, E.UPLOAD_REJECTED),
)
async def stream_upload(
    request: Request,
    uow: Uow,
    me: CurrentCustomer,
    category: Annotated[UploadCategory, Query()],
    filename: Annotated[str, Query(min_length=1, max_length=255)],
    content_type: Annotated[str, Header()],
    content_length: Annotated[int | None, Header()] = None,
) -> dict[str, Any]:
    """Streamed upload."""
    upload = await facade(request, uow).stream_upload(
        me,
        category=category,
        filename=filename,
        content_type=content_type.split(";")[0].strip().lower(),
        declared_size=content_length,
        body=request.stream(),
    )
    return ok(upload_out(upload), message="Upload completed")


@router.get(
    "/{upload_id}/download-url",
    summary="Download my file",
    description=describe("Presigned GET (5 min, attachment) for one of my uploads once READY (scanned).", who=WHO),
    operation_id="customer_uploads_download_url",
    response_model=Envelope[DownloadLinkOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.UPLOAD_NOT_READY),
)
async def download_url(upload_id: uuid.UUID, request: Request, uow: Uow, me: CurrentCustomer) -> dict[str, Any]:
    """Download URL."""
    link = await proxy(request, uow).download_link(me, upload_id, any_owner=False)
    return ok({"url": link.url, "expires_at": link.expires_at.isoformat()})
