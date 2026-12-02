"""
PURPOSE:    @require_permissions('module:action', ..., outlet_param=...) for admin endpoints, the PermissionChecker
            dependency behind it, and AdminAccess (principal + effective permissions) for handlers that need them.
LAYER:      modules / rbac (API wiring)
DEPENDS ON: modules.auth.dependencies (get_current_admin), modules.rbac.cache, core.container
USED BY:    every admin router

Check order (see effective.py): global SUPER_ADMIN bypass -> DENY override wins -> global or outlet grant -> deny.
The principal comes from get_current_admin (FastAPI caches it per request, so the guard runs once even if the
handler also asks for CurrentAdmin).
"""

from __future__ import annotations

import functools
import inspect
import typing
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, TypeVar

from fastapi import Depends, Request

from app.common.static_data.error_codes import ErrorCode
from app.core.container import AppContainer
from app.core.exceptions import AppError, ForbiddenError
from app.core.logging import LoggerName, get_logger
from app.modules.auth.dependencies import get_current_admin
from app.modules.auth.principal import Principal
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.effective import EffectivePermissions

security_log = get_logger(LoggerName.SECURITY)
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


class PermissionDeniedError(ForbiddenError):
    """403 PERMISSION_DENIED (names the missing permission; never which roles would grant it)."""

    code = ErrorCode.PERMISSION_DENIED


@dataclass(frozen=True, slots=True)
class AdminAccess:
    """The caller and what they may do (already checked for this endpoint)."""

    principal: Principal
    permissions: EffectivePermissions
    outlet_id: str | None


def get_permission_proxy(request: Request) -> PermissionCacheProxy:
    """The cache proxy over this process's Redis + session factory (cheap; no I/O)."""
    container: AppContainer = request.state.container
    return PermissionCacheProxy(container.redis, container.settings, container.session_factory)


async def get_effective_permissions(
    principal: Annotated[Principal, Depends(get_current_admin)],
    proxy: Annotated[PermissionCacheProxy, Depends(get_permission_proxy)],
) -> EffectivePermissions:
    """The caller's effective permissions (cache hit: 1 Redis call, 0 queries)."""
    return await proxy.get(principal.subject_id)


class PermissionChecker:
    """FastAPI dependency: 403 unless the caller holds every required permission at the requested scope."""

    def __init__(self, permissions: tuple[str, ...], outlet_param: str | None, any_outlet: bool = False) -> None:
        self.permissions = permissions
        self.outlet_param = outlet_param
        self.any_outlet = any_outlet

    async def __call__(
        self,
        request: Request,
        principal: Annotated[Principal, Depends(get_current_admin)],
        effective: Annotated[EffectivePermissions, Depends(get_effective_permissions)],
    ) -> AdminAccess:
        outlet_id = self._outlet(request)
        if self.any_outlet and outlet_id is None:
            # List endpoints: allowed if held anywhere; the service then filters rows by effective.outlet_scope().
            missing = [p for p in self.permissions if not effective.allows_somewhere(p)]
        else:
            missing = [p for p in self.permissions if not effective.allows(p, outlet_id)]
        if missing:
            security_log.warning(
                "security.permission_denied",
                admin_id=str(principal.subject_id),
                required=list(self.permissions),
                missing=missing,
                outlet_id=outlet_id,
            )
            raise PermissionDeniedError(f"Missing required permission: {missing[0]}")
        return AdminAccess(principal=principal, permissions=effective, outlet_id=outlet_id)

    def _outlet(self, request: Request) -> str | None:
        if self.outlet_param is None:
            return None
        raw = request.path_params.get(self.outlet_param) or request.query_params.get(self.outlet_param)
        if raw is None:
            return None
        try:
            return str(uuid.UUID(str(raw)))
        except ValueError as exc:
            raise AppError(f"{self.outlet_param} must be a UUID") from exc


def require_permissions(
    *permissions: str, outlet_param: str | None = None, any_outlet: bool = False
) -> Callable[[F], F]:
    """
    PATTERN: Decorator. Wraps an endpoint so it can only run after PermissionChecker allowed the caller.

    WHY: the required permission sits next to the route, is impossible to forget in the handler body, and is
        machine-readable (`__required_permissions__`): a contract test checks every admin route has one and that
        its Swagger description names it.

    HOW TO EXTEND:
        @router.get("/outlets/{outlet_id}/orders", description="... Required permission: `order:read` ...")
        @require_permissions("order:read", outlet_param="outlet_id")
        async def list_orders(outlet_id: UUID, access: AdminAccess) -> ...:   # `access` is optional
    A parameter annotated `AdminAccess` receives the checked access; otherwise a hidden one is added.
    `any_outlet=True` (list endpoints): passes if the permission is held globally OR for at least one outlet; the
    handler MUST then filter by `access.permissions.outlet_scope(permission)`.

    USED BY: all permission-protected admin routes.
    """
    checker = PermissionChecker(tuple(str(p) for p in permissions), outlet_param, any_outlet)

    def decorator(endpoint: F) -> F:
        # Resolve annotations NOW: FastAPI would evaluate string annotations in THIS module's globals otherwise.
        hints = typing.get_type_hints(endpoint, include_extras=True)
        signature = inspect.signature(endpoint)
        params: list[inspect.Parameter] = []
        declared: str | None = None
        for original in signature.parameters.values():
            annotation = hints.get(original.name, original.annotation)
            if annotation is AdminAccess:
                declared = original.name
                params.append(original.replace(annotation=AdminAccess, default=Depends(checker)))
            else:
                params.append(original.replace(annotation=annotation))
        hidden = declared is None
        injected_name = declared or "_rbac_access"
        if hidden:
            params.append(
                inspect.Parameter(
                    injected_name, inspect.Parameter.KEYWORD_ONLY, annotation=AdminAccess, default=Depends(checker)
                )
            )

        @functools.wraps(endpoint)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if hidden:
                kwargs.pop(injected_name, None)
            return await endpoint(*args, **kwargs)

        wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
            parameters=params, return_annotation=hints.get("return", signature.return_annotation)
        )
        wrapper.__required_permissions__ = checker.permissions  # type: ignore[attr-defined]
        wrapper.__annotations__ = {}  # the rewritten signature is the source of truth
        return typing.cast(F, wrapper)

    return decorator


CurrentPermissions = Annotated[EffectivePermissions, Depends(get_effective_permissions)]
