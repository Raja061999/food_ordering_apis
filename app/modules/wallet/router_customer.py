"""
PURPOSE:    Customer wallet endpoints (6b): `GET /wallet` (balance + statement), `POST /wallet/topups` (add money
            through the payment gateway: the mock simulation), `GET /wallet/topups/{id}`.
LAYER:      modules / wallet (HTTP)
DEPENDS ON: wallet (service, topups, schemas), auth.dependencies, api.docs
USED BY:    app.api.customer_app
RULES: a wallet is visible only to its customer. Top-ups need an Idempotency-Key (same key + amount -> the stored
       answer). Responses are `Cache-Control: no-store` (balances are never cached, SPEC).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, get_request_uow
from app.modules.wallet.schemas import TopupIn, TopupOut, WalletOut
from app.modules.wallet.service import PAGE_MAX, wallet_view
from app.modules.wallet.topups import create_topup, topup_detail

router = APIRouter()
TAG = "Customer - Wallet"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


@router.get(
    "/wallet",
    tags=[TAG],
    summary="My wallet",
    description=describe(
        "My wallet balance and its movements, newest first (top-ups, order payments and their reversals, refunds, "
        "staff adjustments). Every movement is a double-entry ledger entry that is never changed afterwards.",
        who="A logged-in customer (their own wallet)",
        rules=f"Keyset pages: pass `next_cursor` back as `cursor`. `limit` 1-{PAGE_MAX} (default 20).",
    ),
    operation_id="customer_wallet_get",
    response_model=Envelope[WalletOut],
    responses=responses_for(*AUTH, E.VALIDATION_ERROR, E.RATE_LIMITED),
)
async def get_wallet(
    request: Request,
    principal: CurrentCustomer,
    uow: Uow,
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    """My wallet."""
    view = await wallet_view(
        uow.session, request.state.container.settings, principal.subject_id, limit=limit, cursor=cursor
    )
    return ok(view.model_dump(mode="json"))


@router.post(
    "/wallet/topups",
    tags=[TAG],
    status_code=202,
    summary="Add money to my wallet",
    description=describe(
        "Starts a top-up: a payment intent for the amount (`payment.pay_url`). When the payment provider reports "
        "the capture, the amount is credited to the wallet (one TOPUP ledger entry). Poll "
        "`GET /wallet/topups/{id}` for CREDITED.",
        who="A logged-in customer",
        rules="**Idempotency-Key header is required** (same key + amount -> the same answer; another amount -> 409 "
        "IDEMPOTENCY_KEY_REUSED). Amount bounds `WALLET_TOPUP_MIN_PAISE`..`WALLET_TOPUP_MAX_PAISE`; the wallet may "
        "not exceed `WALLET_MAX_BALANCE_PAISE` (422 WALLET_LIMIT_EXCEEDED). Provider down -> 503 "
        "PAYMENT_GATEWAY_UNAVAILABLE (the top-up FAILED, nothing charged).",
        notes="Money that arrives is always credited, even after the top-up expired on our side (capture wins).",
    ),
    operation_id="customer_wallet_topup",
    response_model=Envelope[TopupOut],
    responses=responses_for(
        *AUTH,
        E.IDEMPOTENCY_KEY_REUSED,
        E.WALLET_LIMIT_EXCEEDED,
        E.PAYMENT_GATEWAY_UNAVAILABLE,
        E.VALIDATION_ERROR,
        E.RATE_LIMITED,
    ),
)
async def topup(
    body: TopupIn,
    request: Request,
    principal: CurrentCustomer,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
) -> JSONResponse:
    """Top up."""
    status, envelope = await create_topup(
        request.state.container, principal.subject_id, idempotency_key, body.amount_paise
    )
    return JSONResponse(envelope, status_code=status)


@router.get(
    "/wallet/topups/{topup_id}",
    tags=[TAG],
    summary="One of my top-ups",
    description=describe(
        "A top-up's status (PENDING / CREDITED / FAILED / EXPIRED) and its payment.",
        who="Its customer (anyone else: 404)",
    ),
    operation_id="customer_wallet_topup_get",
    response_model=Envelope[TopupOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_topup(topup_id: uuid.UUID, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """One top-up."""
    return ok(await topup_detail(uow.session, principal.subject_id, topup_id))
