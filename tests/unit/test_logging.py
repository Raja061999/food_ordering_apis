"""Log processors: secrets are redacted; request context is attached to every line."""

from __future__ import annotations

from typing import Any

from app.core.context import RequestContext, reset_request_context, set_request_context
from app.core.logging import REDACTED, add_request_context, redact_sensitive


def test_redacts_sensitive_keys_and_embedded_credentials() -> None:
    event: dict[str, Any] = {
        "event": "login",
        "password": "hunter2",
        "otp": "123456",
        "nested": {"refresh_token": "abc", "ok": "visible"},
        "dsn": "postgresql://user:hunter2@db:5432/x",
        "header": "Bearer eyJhbGciOi.payload.sig",
    }
    out = redact_sensitive(None, "info", event)
    assert out["password"] == REDACTED
    assert out["otp"] == REDACTED
    assert out["nested"] == {"refresh_token": REDACTED, "ok": "visible"}
    assert "hunter2" not in out["dsn"]
    assert "eyJ" not in out["header"]


def test_request_context_fields_injected() -> None:
    token = set_request_context(RequestContext(request_id="req-12345678", user_id="u1"))
    try:
        out = add_request_context(None, "info", {"event": "x"})
    finally:
        reset_request_context(token)
    assert out["request_id"] == "req-12345678"
    assert out["user_id"] == "u1"
    assert "request_id" not in add_request_context(None, "info", {"event": "y"})
