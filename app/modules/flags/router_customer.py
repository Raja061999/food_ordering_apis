"""
PURPOSE:    Customer endpoint GET /api/v1/customer/feature-flags: the caller's values of the CLIENT-VISIBLE flags, by
            public alias.
LAYER:      modules / flags (HTTP)
DEPENDS ON: modules.flags (service, evaluator), static_data.feature_flags (registry + aliases)
USED BY:    app.api.customer_app

CONTRACT (aliases are a public API: renaming one is a breaking change for app clients):
  - response = `{"flags": {public_name: bool}}`, sorted by alias; ONLY flags registered as client_visible AND not
    hidden by their stored `client_visible`. Never: internal keys, rollout percentages, rules, reason codes, buckets.
  - subject: the logged-in customer (Bearer, optional) or the client's stable `X-Device-Id`; with neither, every flag
    serves its safe default (never a random per-request bucket). Optional `outlet_id` for outlet-level flags.
  - `Cache-Control: private, max-age=60` + `Vary: Authorization, X-Device-Id`; the global rate limiter applies.
PERF: 0 queries and 0 Redis calls for the evaluation (in-process snapshot); a token adds the auth guard's checks.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.feature_flags import Audience
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.surfaces import Surface
from app.modules.auth.dependencies import customer_bearer
from app.modules.auth.guard import AccessTokenGuard
from app.modules.auth.principal import Principal
from app.modules.flags.dependencies import get_flags
from app.modules.flags.evaluator import FlagContext
from app.modules.flags.schemas import CustomerFlagsOut
from app.modules.flags.service import FlagService, registry_items

router = APIRouter(tags=["Customer - Feature flags"])
DEVICE_ID_PATTERN = r"^[A-Za-z0-9_-]{16,64}$"
CACHE_CONTROL = "private, max-age=60"


async def optional_customer(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(customer_bearer)]
) -> Principal | None:
    """The customer if a Bearer token is sent (an INVALID token is still 401); None for anonymous callers."""
    if credentials is None:
        return None
    return await AccessTokenGuard(request.state.container).authenticate(
        credentials.credentials, Surface.CUSTOMER, request.scope
    )


def customer_flag_map(flags: FlagService, ctx: FlagContext) -> dict[str, bool]:
    """{public_name: value} for exposed client-visible flags, sorted by alias (stable order)."""
    out: dict[str, bool] = {}
    for spec in registry_items():
        if not spec.client_visible or spec.public_name is None:
            continue
        state = flags.state(spec.key.value)
        if state is not None and not state.client_visible:
            continue  # hidden by ops: omitted, not "false"
        out[spec.public_name] = flags.evaluate(spec.key, ctx).value
    return dict(sorted(out.items()))


@router.get(
    "/feature-flags",
    summary="My feature flags",
    description=describe(
        "The caller's values of the client-visible feature flags, keyed by their PUBLIC alias (an API contract: an "
        "alias never changes meaning; renaming one is a breaking change). Only booleans: no rollout percentages, "
        "rules or internal names. Logged in: evaluated for the customer. Anonymous: send a stable `X-Device-Id` "
        "(16-64 chars `[A-Za-z0-9_-]`, generated once per install); without one every flag is its default.",
        who="Anyone (login optional)",
        notes="**Query cost:** 0 queries for the evaluation (in-process snapshot). `Cache-Control: private, "
        "max-age=60`.",
    ),
    operation_id="customer_feature_flags",
    response_model=Envelope[CustomerFlagsOut],
    responses=responses_for(E.VALIDATION_ERROR, E.RATE_LIMITED, E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED),
)
async def my_flags(
    response: Response,
    flags: Annotated[FlagService, Depends(get_flags)],
    principal: Annotated[Principal | None, Depends(optional_customer)],
    device_id: Annotated[str | None, Header(alias="X-Device-Id", pattern=DEVICE_ID_PATTERN)] = None,
    outlet_id: Annotated[uuid.UUID | None, Query()] = None,
) -> dict[str, Any]:
    """Customer flags."""
    if principal is not None:
        ctx = FlagContext(subject_id=str(principal.subject_id), audience=Audience.CUSTOMER)
    else:
        ctx = FlagContext(subject_id=device_id, audience=Audience.ANONYMOUS)
    if outlet_id is not None:
        ctx = FlagContext(subject_id=ctx.subject_id, audience=ctx.audience, outlet_id=str(outlet_id))
    response.headers["Cache-Control"] = CACHE_CONTROL
    response.headers["Vary"] = "Authorization, X-Device-Id"
    return ok(CustomerFlagsOut(flags=customer_flag_map(flags, ctx)).model_dump(mode="json"))
