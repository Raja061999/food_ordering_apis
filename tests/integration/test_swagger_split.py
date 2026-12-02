"""Two surfaces, two independent OpenAPI documents and Swagger UIs."""

from __future__ import annotations

import httpx

from tests.conftest import ClientFactory


async def test_each_surface_has_its_own_docs(client: httpx.AsyncClient) -> None:
    customer = (await client.get("/api/v1/customer/openapi.json")).json()
    admin = (await client.get("/api/v1/admin/openapi.json")).json()
    assert customer["info"]["title"].endswith("Customer")
    assert admin["info"]["title"].endswith("Admin")
    assert "/debug/n-plus-one" in admin["paths"]
    assert "/debug/n-plus-one" not in customer["paths"]
    assert admin["servers"] == [{"url": "/api/v1/admin"}]  # "Try it out" hits the mounted prefix

    for path in ("/api/v1/customer/docs", "/api/v1/admin/docs"):
        resp = await client.get(path)
        assert resp.status_code == 200
        assert "swagger-ui" in resp.text
        assert "cdn.jsdelivr.net" in resp.headers["content-security-policy"]

    assert (await client.get("/docs")).status_code == 404  # root app publishes no schema


async def test_debug_routes_absent_when_disabled(make_client: ClientFactory) -> None:
    client = await make_client(DEBUG_ROUTES_ENABLED=False)
    admin = (await client.get("/api/v1/admin/openapi.json")).json()
    assert not [path for path in admin["paths"] if path.startswith("/debug")]
    assert (await client.get("/api/v1/admin/debug/n-plus-one")).status_code == 404
