"""/metrics: root-only, hidden from Swagger, protected in prod, low-cardinality labels."""

from __future__ import annotations

from tests.conftest import ClientFactory

PROD = {
    "ENV": "prod",
    "FORCE_HTTPS": True,
    "DEBUG_ROUTES_ENABLED": False,
    "ALLOWED_HOSTS": ["testserver"],
    "ARGON2_MEMORY_KIB": 19456,
    "NOTIFICATION_PROVIDER": "noop",
    "PAYMENT_GATEWAY": "disabled",
}


async def test_open_in_test_env_and_uses_route_templates(make_client: ClientFactory) -> None:
    client = await make_client()
    await client.get("/api/v1/admin/debug/n-plus-one", params={"n": 1})
    await client.get("/api/v1/customer/no/such/path/order-zq7xk")
    resp = await client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text
    assert 'http_requests_total{method="GET",route="/api/v1/admin/debug/n-plus-one",status="200"}' in body
    assert 'route="unmatched"' in body  # raw paths never become labels
    # the raw path must not appear as a label (a bare number would also match metric VALUES, e.g. timestamps)
    assert "zq7xk" not in body and "/no/such/path" not in body
    assert "db_query_duration_seconds_bucket" in body
    assert "revocation_mirror_failures_total" in body


async def test_not_in_either_swagger(make_client: ClientFactory) -> None:
    client = await make_client()
    for surface in ("customer", "admin"):
        spec = (await client.get(f"/api/v1/{surface}/openapi.json")).json()
        assert "/metrics" not in spec["paths"]


async def test_token_required_when_configured(make_client: ClientFactory) -> None:
    client = await make_client(**PROD, METRICS_TOKEN="s" * 32)
    assert (await client.get("https://testserver/metrics")).status_code == 401
    assert (
        await client.get("https://testserver/metrics", headers={"Authorization": "Bearer wrong"})
    ).status_code == 403
    ok = await client.get("https://testserver/metrics", headers={"Authorization": f"Bearer {'s' * 32}"})
    assert ok.status_code == 200


async def test_ip_allowlist(make_client: ClientFactory) -> None:
    allowed = await make_client(**PROD, METRICS_ALLOWED_IPS=["127.0.0.0/8"])
    assert (await allowed.get("https://testserver/metrics")).status_code == 200
    denied = await make_client(**PROD, METRICS_ALLOWED_IPS=["10.0.0.0/8"])
    assert (await denied.get("https://testserver/metrics")).status_code == 403
