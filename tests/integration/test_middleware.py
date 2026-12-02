"""The SPEC 2.2 middleware stack, end to end through the real app (SQLite + fakeredis)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import fakeredis
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from structlog.testing import capture_logs

from app.core.middleware.body_limit import BodyLimitMiddleware
from tests.conftest import ADMIN_ORIGIN, CUSTOMER_ORIGIN, ClientFactory, make_settings

N1 = "/api/v1/admin/debug/n-plus-one"


# ---------------------------------------------------------------- request id
async def test_request_id_generated_and_echoed(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert len(resp.headers["x-request-id"]) == 32


async def test_valid_incoming_request_id_kept_invalid_replaced(client: httpx.AsyncClient) -> None:
    kept = await client.get("/health/live", headers={"X-Request-ID": "client-abc-123"})
    assert kept.headers["x-request-id"] == "client-abc-123"
    replaced = await client.get("/health/live", headers={"X-Request-ID": "bad id\nINJECTED"})
    assert replaced.headers["x-request-id"] != "bad id\nINJECTED"


# ---------------------------------------------------------------- security headers
async def test_security_headers_strict_csp_on_api(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["content-security-policy"].startswith("default-src 'none'")
    assert "strict-transport-security" not in resp.headers  # plain http in tests


async def test_hsts_when_https_forced(make_client: ClientFactory) -> None:
    client = await make_client(FORCE_HTTPS=True)
    resp = await client.get("https://testserver/health/live")
    assert "max-age=" in resp.headers["strict-transport-security"]
    redirect = await client.get("http://testserver/api/v1/customer/x", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["location"].startswith("https://")


# ---------------------------------------------------------------- CORS per surface
async def _preflight(client: httpx.AsyncClient, path: str, origin: str) -> httpx.Response:
    return await client.options(path, headers={"Origin": origin, "Access-Control-Request-Method": "GET"})


async def test_cors_whitelist_is_per_surface(client: httpx.AsyncClient) -> None:
    ok_customer = await _preflight(client, "/api/v1/customer/anything", CUSTOMER_ORIGIN)
    assert ok_customer.headers["access-control-allow-origin"] == CUSTOMER_ORIGIN
    ok_admin = await _preflight(client, N1, ADMIN_ORIGIN)
    assert ok_admin.headers["access-control-allow-origin"] == ADMIN_ORIGIN

    # The admin console origin must not be able to call the customer surface, and vice versa.
    crossed = await _preflight(client, "/api/v1/customer/anything", ADMIN_ORIGIN)
    assert "access-control-allow-origin" not in crossed.headers
    crossed = await _preflight(client, N1, CUSTOMER_ORIGIN)
    assert "access-control-allow-origin" not in crossed.headers


# ---------------------------------------------------------------- trusted host
async def test_bad_host_rejected_with_envelope_but_health_exempt(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/v1/customer/x", headers={"Host": "evil.example"})
    assert resp.status_code == 400
    assert resp.json()["errors"][0]["code"] == "HOST_NOT_ALLOWED"
    assert (await client.get("/health/live", headers={"Host": "10.0.0.7:8000"})).status_code == 200


# ---------------------------------------------------------------- rate limiting
async def test_rate_limit_429_with_retry_after(make_client: ClientFactory) -> None:
    client = await make_client(RATE_LIMIT_DEFAULT=3)
    statuses = [(await client.get("/api/v1/customer/products")).status_code for _ in range(4)]
    assert statuses == [404, 404, 404, 429]
    resp = await client.get("/api/v1/customer/products")
    assert resp.status_code == 429
    assert int(resp.headers["retry-after"]) >= 1
    assert resp.headers["x-ratelimit-remaining"] == "0"
    assert resp.json()["errors"][0]["code"] == "RATE_LIMITED"
    assert resp.json()["meta"]["request_id"] == resp.headers["x-request-id"]
    # Health probes are never limited.
    assert (await client.get("/health/live")).status_code == 200


async def test_auth_group_is_stricter_and_separate(make_client: ClientFactory) -> None:
    client = await make_client(RATE_LIMIT_AUTH=2, RATE_LIMIT_DEFAULT=100)
    login = [(await client.post("/api/v1/customer/auth/login")).status_code for _ in range(3)]
    assert login[-1] == 429
    assert (await client.get("/api/v1/customer/products")).status_code == 404  # other group unaffected


async def test_redis_down_fails_open_except_auth(
    make_client: ClientFactory, redis_server: fakeredis.FakeServer
) -> None:
    client = await make_client()
    redis_server.connected = False
    assert (await client.get("/api/v1/customer/products")).status_code == 404  # fail open
    resp = await client.post("/api/v1/customer/auth/login")  # fail closed
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


# ---------------------------------------------------------------- body limit
async def test_body_limit_by_content_length(make_client: ClientFactory) -> None:
    client = await make_client(BODY_LIMIT_BYTES=100)
    resp = await client.post("/api/v1/customer/x", content=b"x" * 101)
    assert resp.status_code == 413
    assert resp.json()["errors"][0]["code"] == "PAYLOAD_TOO_LARGE"


async def test_body_limit_on_streamed_body_returns_413_envelope(client: httpx.AsyncClient) -> None:
    # Chunked upload with no Content-Length: the limit trips while the route is reading the body.
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(30):
            yield b"x" * 50_000

    with capture_logs() as logs:
        resp = await client.post("/api/v1/admin/debug/echo-size", content=chunks())
    assert resp.status_code == 413
    assert resp.json()["errors"][0]["code"] == "PAYLOAD_TOO_LARGE"
    assert "unhandled_exception" not in [e["event"] for e in logs]


async def test_body_limit_on_streamed_body_without_content_length() -> None:
    async def echo(request: Request) -> PlainTextResponse:
        return PlainTextResponse(str(len(await request.body())))

    app = BodyLimitMiddleware(
        Starlette(routes=[Route("/", echo, methods=["POST"])]), make_settings(BODY_LIMIT_BYTES=100)
    )

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(5):
            yield b"x" * 40

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/", content=chunks())).status_code == 413
        assert (await c.post("/", content=b"x" * 100)).text == "100"


# ---------------------------------------------------------------- gzip
async def test_gzip_large_responses(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/v1/admin/openapi.json", headers={"Accept-Encoding": "gzip"})
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json()["info"]["title"]  # httpx transparently decompressed
    raw = await client.get("/health/live", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in raw.headers  # below GZIP_MIN_BYTES


# ---------------------------------------------------------------- error envelope
async def test_404_405_422_envelopes(client: httpx.AsyncClient) -> None:
    not_found = await client.get("/nope")
    assert not_found.status_code == 404
    assert not_found.json() == {
        "success": False,
        "message": "The requested resource was not found.",
        "data": None,
        "meta": {"request_id": not_found.headers["x-request-id"]},
        "errors": [{"code": "NOT_FOUND", "detail": "The requested resource was not found."}],
    }
    assert (await client.get("/api/v1/admin/nope")).json()["errors"][0]["code"] == "NOT_FOUND"

    not_allowed = await client.post(N1)
    assert not_allowed.status_code == 405
    assert not_allowed.json()["errors"][0]["code"] == "METHOD_NOT_ALLOWED"

    invalid = await client.get(N1, params={"n": 0})
    assert invalid.status_code == 422
    err = invalid.json()["errors"][0]
    assert err["code"] == "VALIDATION_ERROR"
    assert err["field"] == "query.n"


async def test_500_envelope_without_stack_trace_logged_once(client: httpx.AsyncClient) -> None:
    with capture_logs() as logs:
        resp = await client.get("/api/v1/admin/debug/boom")
    assert resp.status_code == 500
    body = resp.json()
    assert body["errors"] == [{"code": "INTERNAL_ERROR", "detail": "An unexpected error occurred."}]
    assert "Traceback" not in resp.text
    assert "deliberate" not in resp.text
    assert body["meta"]["request_id"] == resp.headers["x-request-id"]
    assert [e["event"] for e in logs].count("unhandled_exception") == 1
    access = next(e for e in logs if e["event"] == "http.request")
    assert access["status"] == 500


# ---------------------------------------------------------------- access log + DB profiler (SPEC 2.3 / 2.4)
async def test_access_log_has_db_counters_and_n_plus_one_fires(client: httpx.AsyncClient) -> None:
    with capture_logs() as logs:
        resp = await client.get(N1, params={"n": 12})
    assert resp.status_code == 200
    assert resp.headers["x-db-query-count"] == "13"
    assert float(resp.headers["x-db-time-ms"]) > 0

    n1 = [e for e in logs if e["event"] == "db.possible_n_plus_one"]
    assert len(n1) == 1
    assert n1[0]["threshold"] == 10
    assert n1[0]["caller"].startswith("app.api.debug:n_plus_one:")

    access = next(e for e in logs if e["event"] == "http.request")
    assert access["method"] == "GET"
    assert access["status"] == 200
    assert access["query_count"] == 13
    assert access["db_time_ms"] > 0
    assert access["n_plus_one_suspects"] == [n1[0]["fingerprint_id"]]
    assert access["latency_ms"] > 0
    assert access["bytes"] > 0


async def test_no_n_plus_one_below_threshold(client: httpx.AsyncClient) -> None:
    with capture_logs() as logs:
        resp = await client.get(N1, params={"n": 5})
    assert resp.headers["x-db-query-count"] == "6"
    assert not [e for e in logs if e["event"] == "db.possible_n_plus_one"]


async def test_counters_isolated_between_requests(client: httpx.AsyncClient) -> None:
    await client.get(N1, params={"n": 12})
    resp = await client.get("/health/live")
    assert resp.headers["x-db-query-count"] == "0"
