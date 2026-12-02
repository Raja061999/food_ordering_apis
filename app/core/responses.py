"""
PURPOSE:    The single response envelope { success, message, data, meta, errors } used by every endpoint,
            exception handler and middleware-generated error (429, 413, 400 host, 503).
LAYER:      core
DEPENDS ON: pydantic, starlette, static_data.error_codes
USED BY:    core.middleware.*, core.exceptions handlers, api.* routers (as response_model)
"""

from __future__ import annotations

from typing import Any

import orjson
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode


class ErrorItem(BaseModel):
    """One machine-readable error. `field` is set for validation errors (dotted path)."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"code": "VALIDATION_ERROR", "field": "body.qty", "detail": "Input should be greater than 0"}]
        }
    )

    code: str = Field(description="Stable error code from static_data.error_codes", examples=["NOT_FOUND"])
    detail: str | None = Field(default=None, description="Human-readable detail, safe to show")
    field: str | None = Field(default=None, description="Dotted path of the offending input field")


class Envelope[T](BaseModel):
    """Standard API envelope. `data` is typed per endpoint via `Envelope[MySchema]`."""

    success: bool = Field(description="True when the request succeeded")
    message: str = Field(description="Short human-readable summary", examples=["OK"])
    data: T | None = Field(default=None, description="Endpoint payload")
    meta: dict[str, Any] = Field(default_factory=dict, description="Pagination, request_id, timings ...")
    errors: list[ErrorItem] = Field(default_factory=list, description="Empty on success")


class JSONBytesResponse(Response):
    """orjson-backed JSON response (FastAPI's ORJSONResponse is deprecated in recent versions)."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return orjson.dumps(content, option=orjson.OPT_NON_STR_KEYS)


def error_body(
    code: ErrorCode,
    *,
    message: str | None = None,
    errors: list[ErrorItem] | None = None,
    request_id: str | None = None,
    data: Any = None,
) -> dict[str, Any]:
    """Build the envelope dict for an error (no stack traces, no internals; `data` only from AppError.data)."""
    spec = ERROR_SPECS[code]
    items = errors or [ErrorItem(code=code.value, detail=message or spec.message)]
    meta: dict[str, Any] = {"request_id": request_id} if request_id else {}
    return {
        "success": False,
        "message": message or spec.message,
        "data": data,
        "meta": meta,
        "errors": [item.model_dump(exclude_none=True) for item in items],
    }


def error_response(
    code: ErrorCode,
    *,
    message: str | None = None,
    errors: list[ErrorItem] | None = None,
    request_id: str | None = None,
    status_code: int | None = None,
    headers: dict[str, str] | None = None,
    data: Any = None,
) -> JSONBytesResponse:
    """Ready-to-send error response; also usable from pure ASGI middleware via `await resp(scope, receive, send)`."""
    return JSONBytesResponse(
        error_body(code, message=message, errors=errors, request_id=request_id, data=data),
        status_code=status_code or ERROR_SPECS[code].http_status,
        headers=headers,
    )


def ok(data: Any = None, *, message: str = "OK", meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Success envelope as a dict; pair with `response_model=Envelope[T]` for Swagger + validation."""
    return {"success": True, "message": message, "data": data, "meta": meta or {}, "errors": []}
