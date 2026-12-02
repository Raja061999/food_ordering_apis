"""
PURPOSE:    FastAPI dependencies: SEPARATE current-principal resolvers per audience, service factories, device info.
LAYER:      modules / auth (API wiring)
DEPENDS ON: modules.auth.guard, core.uow
USED BY:    every router that needs an authenticated caller

RULE: `get_current_customer` verifies only against the CUSTOMER key ring + aud="customer"; `get_current_admin`
      only against ADMIN. A token of one surface is rejected by the other's dependency (WRONG_AUDIENCE / invalid
      kid), independently of which app the route is mounted on.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.container import AppContainer
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.guard import AccessTokenGuard
from app.modules.auth.principal import Principal
from app.modules.auth.service_admin import AdminAuthService
from app.modules.auth.service_customer import CustomerAuthService
from app.modules.auth.sessions import DeviceInfo

# auto_error=False: missing credentials become our own 401 envelope, not FastAPI's default 403.
customer_bearer = HTTPBearer(
    auto_error=False, scheme_name="CustomerBearer", description="Customer access token (aud=customer)"
)
admin_bearer = HTTPBearer(auto_error=False, scheme_name="AdminBearer", description="Admin access token (aud=admin)")


def _container(request: Request) -> AppContainer:
    container: AppContainer = request.state.container
    return container


async def get_current_customer(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(customer_bearer)]
) -> Principal:
    """Authenticated customer, or 401."""
    return await AccessTokenGuard(_container(request)).authenticate(
        credentials.credentials if credentials else None, Surface.CUSTOMER, request.scope
    )


async def get_current_admin(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(admin_bearer)]
) -> Principal:
    """Authenticated staff member, or 401. Phase 2b adds permission checks on top."""
    return await AccessTokenGuard(_container(request)).authenticate(
        credentials.credentials if credentials else None, Surface.ADMIN, request.scope
    )


def self_service[F: Callable[..., Awaitable[Any]]](endpoint: F) -> F:
    """
    Marks an admin route that acts ONLY on the caller's own account / session (me, my sessions, logout, change
    password, my permissions). It still requires a valid admin token (the route must depend on get_current_admin);
    it just needs no permission. The route-coverage test requires every admin route to be either
    @require_permissions, @self_service, or one of the few public auth routes.
    """
    endpoint.__self_service__ = True  # type: ignore[attr-defined]
    return endpoint


CurrentCustomer = Annotated[Principal, Depends(get_current_customer)]
CurrentAdmin = Annotated[Principal, Depends(get_current_admin)]


async def get_request_uow(request: Request) -> AsyncIterator[UnitOfWork]:
    """One Unit of Work per request."""
    async with UnitOfWork(_container(request).session_factory) as uow:
        yield uow


async def customer_auth_service(
    request: Request, uow: Annotated[UnitOfWork, Depends(get_request_uow)]
) -> CustomerAuthService:
    """CustomerAuthService bound to this request's Unit of Work."""
    return CustomerAuthService(uow, _container(request))


async def admin_auth_service(
    request: Request, uow: Annotated[UnitOfWork, Depends(get_request_uow)]
) -> AdminAuthService:
    """AdminAuthService bound to this request's Unit of Work."""
    return AdminAuthService(uow, _container(request))


def device_info(request: Request, name: str | None = None) -> DeviceInfo:
    """Client IP (proxy-aware via uvicorn --proxy-headers) and User-Agent for the sessions list."""
    client = request.client
    return DeviceInfo(name=name, ip=client.host if client else None, user_agent=request.headers.get("user-agent"))


CustomerAuth = Annotated[CustomerAuthService, Depends(customer_auth_service)]
AdminAuth = Annotated[AdminAuthService, Depends(admin_auth_service)]
