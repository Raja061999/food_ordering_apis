"""
PURPOSE:    `POST /checkout` (place an order from my cart; Idempotency-Key required) and `GET /checkout/{saga_id}`.
LAYER:      modules / checkout (HTTP)
DEPENDS ON: checkout.facade, checkout.schemas, auth.dependencies, api.docs
USED BY:    app.api.customer_app

RULES: the answer of a key is stored and replayed with its original status code; responses are no-store.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.modules.auth.dependencies import CurrentCustomer
from app.modules.checkout.facade import CheckoutFacade
from app.modules.checkout.schemas import CheckoutOut, CheckoutPendingOut, CheckoutRequestBody, CheckoutStatusOut

router = APIRouter()
TAG = "Customer - Checkout"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)


@router.post(
    "/checkout",
    tags=[TAG],
    status_code=201,
    summary="Place an order from my cart",
    description=describe(
        "Places an order from my cart at the price I was shown: re-prices from Postgres, checks that the price "
        "is unchanged (`pricing_hash`) and that the cart is checkout-ready, then runs the checkout saga "
        "(reserve stock -> reserve coupon -> COD: place the order -> 201 with the order; ONLINE: create the payment "
        "intent -> **202** with `payment.pay_url`; the order is placed when the provider reports the capture). "
        "Poll `GET /checkout/{saga_id}` or repeat the request with the SAME key: 202 while the payment is pending, "
        "then the final answer (201 with the order, or the payment failure).",
        who="A logged-in customer (their own cart)",
        rules="**Idempotency-Key header is required** (8-80 chars `A-Z a-z 0-9 _ -`). The same key + the same body "
        "returns the SAME answer (status and body) and never a second order; the same key with a different body "
        "-> 409 IDEMPOTENCY_KEY_REUSED. One checkout at a time per customer: another in flight -> 409 "
        "CHECKOUT_IN_PROGRESS (or IDEMPOTENCY_IN_PROGRESS for the same key). Refusals write nothing: 422 "
        "CHECKOUT_BLOCKED (blocking issues listed, `data.pricing` = the current price), 409 OUT_OF_STOCK (8c-3b: "
        "when stock is the SOLE root cause: OUT_OF_STOCK lines, plus a MIN_ORDER marked `caused_by=OUT_OF_STOCK`; "
        "anything else blocking too -> 422 CHECKOUT_BLOCKED; `errors` always lists every issue in the fixed order "
        "CART_EMPTY, NO_ADDRESS, NOT_SERVICEABLE, OUTLET_CLOSED, TAX_CONFIG_MISSING, UNAVAILABLE_ITEM, OUT_OF_STOCK, "
        "MIN_ORDER), 409 PRICE_CHANGED "
        "(`data.pricing` = the new price), 422 CART_EMPTY, 422 PAYMENT_METHOD_UNAVAILABLE (5b-1: COD only). "
        "Saga failures (compensated, stored as the key's answer): 409 COUPON_LIMIT_REACHED, 422 COUPON_INVALID / "
        "COUPON_EXPIRED, 409 CART_CHANGED, 409 CHECKOUT_FAILED; ONLINE: 402 PAYMENT_FAILED, 409 PAYMENT_TIMED_OUT, "
        "503 PAYMENT_GATEWAY_UNAVAILABLE (nothing charged). One LIVE checkout per customer: while an ONLINE one waits "
        "for its payment, a new checkout -> 409 CHECKOUT_IN_PROGRESS. **Wallet (6b):** `payment_method=WALLET` "
        "(the wallet pays all; 409 INSUFFICIENT_WALLET_BALANCE otherwise) or `use_wallet=true` (the wallet pays what "
        "it holds first, the rest by COD / ONLINE).",
        side_effects="An order (PENDING) + its lines and first status-log row; the cart becomes CHECKED_OUT; a COD "
        "coupon use is redeemed; `OrderPlaced` is written to the outbox (-> foodapp.orders.events.v1).",
        notes="**503 + Retry-After** = the saga stopped mid-way (e.g. a DB failover): retry with the SAME key; "
        "it resumes where it stopped (the recovery job also finishes or compensates it). **Locks:** Redis "
        "(advisory, fail-open) -> saga row -> cart row -> coupon row.",
    ),
    operation_id="customer_checkout",
    response_model=Envelope[CheckoutOut],
    response_description="201: order placed (COD, or ONLINE once captured). 202: ONLINE payment pending (body: "
    "CheckoutPendingOut).",
    responses={
        202: {"model": Envelope[CheckoutPendingOut], "description": "ONLINE: payment pending"},
        **responses_for(
            *AUTH,
            E.IDEMPOTENCY_KEY_REUSED,
            E.IDEMPOTENCY_IN_PROGRESS,
            E.CHECKOUT_IN_PROGRESS,
            E.CHECKOUT_BLOCKED,
            E.OUT_OF_STOCK,
            E.PRICE_CHANGED,
            E.CART_EMPTY,
            E.PAYMENT_METHOD_UNAVAILABLE,
            E.COUPON_LIMIT_REACHED,
            E.COUPON_INVALID,
            E.COUPON_EXPIRED,
            E.CART_CHANGED,
            E.CHECKOUT_FAILED,
            E.PAYMENT_FAILED,
            E.PAYMENT_TIMED_OUT,
            E.PAYMENT_GATEWAY_UNAVAILABLE,
            E.INSUFFICIENT_WALLET_BALANCE,
            E.NOT_FOUND,
            E.VALIDATION_ERROR,
            E.RATE_LIMITED,
            E.SERVICE_UNAVAILABLE,
        ),
    },
)
async def checkout(
    body: CheckoutRequestBody,
    request: Request,
    principal: CurrentCustomer,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
) -> JSONResponse:
    """Place an order."""
    status, envelope = await CheckoutFacade(request.state.container).checkout(
        principal.subject_id,
        idempotency_key,
        address_id=body.address_id,
        payment_method=body.payment_method,
        pricing_hash=body.pricing_hash,
        use_wallet=body.use_wallet,
    )
    return JSONResponse(envelope, status_code=status)


@router.get(
    "/checkout/{saga_id}",
    tags=[TAG],
    summary="Status of one of my checkouts",
    description=describe(
        "Where a checkout saga is (PRICED .. COMPLETED, or COMPENSATING / FAILED with the reason) and its order.",
        who="The customer who started it (anyone else: 404)",
    ),
    operation_id="customer_checkout_status",
    response_model=Envelope[CheckoutStatusOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def checkout_status(saga_id: uuid.UUID, request: Request, principal: CurrentCustomer) -> dict[str, Any]:
    """Checkout status."""
    view = await CheckoutFacade(request.state.container).saga_view(principal.subject_id, saga_id)
    return ok(CheckoutStatusOut(**view).model_dump(mode="json"))
