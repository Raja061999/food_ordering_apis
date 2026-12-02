"""
Route coverage, CUSTOMER surface (runs in CI, no DB): every customer route requires a customer token
(`get_current_customer` among its dependencies) unless it is on the explicit PUBLIC allowlist below. A new customer
route that is neither fails the build. Guest-cart routes are public but must take the guest token from the
`X-Guest-Cart` HEADER (never a query parameter).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.core.surfaces import Surface
from app.main import create_app
from app.modules.auth.dependencies import get_current_customer
from app.modules.cart.router import coupon_customer, guest_owner
from tests.conftest import make_settings

# The ONLY customer routes reachable without a customer token: (METHOD, path).
PUBLIC: frozenset[tuple[str, str]] = frozenset(
    {
        # authentication
        ("POST", "/auth/register"),
        ("POST", "/auth/register/verify"),
        ("POST", "/auth/otp/request"),
        ("POST", "/auth/login"),
        ("POST", "/auth/login/otp"),
        ("POST", "/auth/refresh"),
        ("POST", "/auth/forgot-password"),
        ("POST", "/auth/reset-password"),
        # browsing: outlets, menus, products, public coupon list, serviceability, client feature flags
        ("GET", "/outlets/nearby"),
        ("GET", "/serviceability"),
        ("GET", "/outlets/{outlet_id}/products"),
        ("GET", "/outlets/{outlet_id}/products/{product_ref}"),
        ("GET", "/outlets/{outlet_id}/menu"),
        ("GET", "/outlets/{outlet_id}/coupons"),
        ("GET", "/feature-flags"),
        # guest carts (authorized by the X-Guest-Cart token instead)
        ("POST", "/guest-cart"),
        ("GET", "/guest-cart"),
        ("DELETE", "/guest-cart"),
        ("POST", "/guest-cart/items"),
        ("PATCH", "/guest-cart/items/{variant_id}"),
        ("DELETE", "/guest-cart/items/{variant_id}"),
        ("PUT", "/guest-cart/coupon"),  # always 401 LOGIN_REQUIRED, no lookup
    }
)
# Dependencies that authenticate a customer themselves (they call get_current_customer once a token is present).
CUSTOMER_AUTH = frozenset({get_current_customer, coupon_customer})


def _walk(routes: list[Any]) -> Iterator[APIRoute]:
    for route in routes:
        if hasattr(route, "original_router"):
            yield from _walk(route.original_router.routes)
        elif isinstance(route, APIRoute):
            yield route


def _calls(dependant: Any) -> set[Any]:
    calls: set[Any] = set()
    for dep in dependant.dependencies:
        calls.add(dep.call)
        calls |= _calls(dep)
    return calls


def _customer_routes() -> list[tuple[str, APIRoute]]:
    app = create_app(make_settings())
    mount = next(r for r in app.routes if getattr(r, "path", "") == Surface.CUSTOMER.prefix)
    sub: FastAPI = mount.app  # type: ignore[attr-defined]
    return [(method, route) for route in _walk(sub.routes) for method in sorted(route.methods or ())]


def test_every_customer_route_needs_a_token_unless_allowlisted() -> None:
    problems = []
    for method, route in _customer_routes():
        authenticated = bool(CUSTOMER_AUTH & _calls(route.dependant))
        public = (method, route.path) in PUBLIC
        if authenticated == public:  # neither, or both (an allowlisted route that authenticates is stale)
            problems.append(f"{method} {route.path}: authenticated={authenticated} allowlisted={public}")
    assert problems == []


def test_the_allowlist_has_no_stale_entries() -> None:
    present = {(method, route.path) for method, route in _customer_routes()}
    assert PUBLIC - present == set()


def test_guest_routes_take_the_token_from_a_header_never_the_query() -> None:
    for method, route in _customer_routes():
        if not route.path.startswith("/guest-cart") or (method, route.path) in {
            ("POST", "/guest-cart"),
            ("PUT", "/guest-cart/coupon"),
        }:
            continue
        assert guest_owner in _calls(route.dependant), f"{method} {route.path} does not require the guest token"
        query_params = {p.name for p in route.dependant.query_params}
        assert not any("token" in q or "guest" in q for q in query_params), f"{route.path} accepts a token in the URL"
    merge = next(r for m, r in _customer_routes() if r.path == "/cart/merge")
    assert guest_owner in _calls(merge.dependant) and get_current_customer in _calls(merge.dependant)
