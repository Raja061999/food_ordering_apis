"""
Route coverage (runs in CI, no DB): every admin route must be EXACTLY one of
  - permission-protected (@require_permissions), and its Swagger description names the permission;
  - @self_service (acts only on the caller), and it must depend on get_current_admin;
  - one of the explicit PUBLIC auth routes below.
A new admin route that is none of these fails the build.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter
from fastapi.routing import APIRoute

from app.main import create_app
from app.modules.auth.dependencies import get_current_admin
from tests.conftest import admin_subapp, make_settings

# The ONLY admin routes reachable without an admin token.
PUBLIC = {
    "/auth/login",
    "/auth/login/2fa",
    "/auth/refresh",
    "/auth/forgot-password",
    "/auth/reset-password",
    "/auth/accept-invite",
}


def _walk(routes: list[Any]) -> Iterator[APIRoute]:
    for route in routes:
        if hasattr(route, "original_router"):
            yield from _walk(route.original_router.routes)
        elif isinstance(route, APIRoute):
            yield route


def _dependency_calls(dependant: Any) -> set[Any]:
    """Every dependency callable reachable from a route (recursive)."""
    calls: set[Any] = set()
    for dep in dependant.dependencies:
        calls.add(dep.call)
        calls |= _dependency_calls(dep)
    return calls


def _admin_routes() -> list[APIRoute]:
    return list(_walk(admin_subapp(create_app(make_settings(DEBUG_ROUTES_ENABLED=True))).routes))


def _kinds(route: APIRoute) -> list[str]:
    kinds = []
    if getattr(route.endpoint, "__required_permissions__", None):
        kinds.append("permission")
    if getattr(route.endpoint, "__self_service__", False):
        kinds.append("self_service")
    if route.path in PUBLIC:
        kinds.append("public")
    return kinds


def test_every_admin_route_is_classified_exactly_once() -> None:
    problems = {f"{sorted(r.methods or [])} {r.path}": _kinds(r) for r in _admin_routes() if len(_kinds(r)) != 1}
    assert problems == {}, "unclassified or doubly classified admin routes"


def test_permission_routes_document_their_permission() -> None:
    for route in _admin_routes():
        for permission in getattr(route.endpoint, "__required_permissions__", ()):
            assert f"`{permission}`" in (route.description or ""), f"{route.path} does not document {permission}"


def test_self_service_routes_still_require_an_admin_token() -> None:
    for route in _admin_routes():
        if getattr(route.endpoint, "__self_service__", False):
            assert get_current_admin in _dependency_calls(route.dependant), (
                f"{route.path} is @self_service but does not authenticate"
            )


def test_public_allowlist_is_not_stale() -> None:
    assert {r.path for r in _admin_routes()} >= PUBLIC


def test_an_unprotected_route_would_be_caught() -> None:
    app = create_app(make_settings())
    sneaky = APIRouter()

    @sneaky.get("/sneaky/export")
    async def export() -> dict[str, str]:
        return {}

    admin_subapp(app).include_router(sneaky)
    flagged = [r.path for r in _walk(admin_subapp(app).routes) if len(_kinds(r)) != 1]
    assert flagged == ["/sneaky/export"]
