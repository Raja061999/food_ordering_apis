"""
PURPOSE:    Checkout saga states (the State pattern's transition table), saga failure reasons, idempotency statuses
            and scopes.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.checkout, modules.payments (5b-2), migrations 0019 / 0021 (CHECK constraints), docs

RULE: forward path PRICED -> STOCK_RESERVED -> COUPON_RESERVED -> [COD] ORDER_PLACED -> COMPLETED,
      [ONLINE] COUPON_RESERVED -> PAYMENT_PENDING -> (payment event) -> PAYMENT_CAPTURED -> ORDER_PLACED -> COMPLETED.
      Any state before a capture may go to COMPENSATING -> FAILED. PAYMENT_CAPTURED and ORDER_PLACED only move
      forward (money was taken / the order exists: recovery completes them, never undoes them; cancel = 5c).
RULE: PAYMENT_PENDING is PARKED: the runner stops there and waits for the payment event (or the recovery job's
      reconciliation with the gateway once the payment times out); the generic step deadline does not apply to it.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class SagaState(StrEnum):
    PRICED = "PRICED"  # validated + priced from Postgres; the snapshot is stored on the saga
    STOCK_RESERVED = "STOCK_RESERVED"  # StockPort held the lines (a no-op until Phase 8)
    COUPON_RESERVED = "COUPON_RESERVED"  # the coupon use is held (or there is no coupon)
    WALLET_DEBITED = "WALLET_DEBITED"  # 6b: the wallet part is debited (one ORDER_PAYMENT entry), or there is none
    PAYMENT_PENDING = "PAYMENT_PENDING"  # ONLINE: a payment intent exists; waiting for the gateway's outcome (5b-2)
    PAYMENT_CAPTURED = "PAYMENT_CAPTURED"  # ONLINE: the money is taken; the order MUST now be placed (5b-2)
    ORDER_PLACED = "ORDER_PLACED"  # order + items + cart CHECKED_OUT + coupon redeemed + OrderPlaced, one transaction
    COMPLETED = "COMPLETED"  # the idempotency response is stored
    COMPENSATING = "COMPENSATING"  # undoing the reservations
    FAILED = "FAILED"  # compensated; the failure is the idempotent answer


S = SagaState
SAGA_TRANSITIONS: MappingProxyType[SagaState, frozenset[SagaState]] = MappingProxyType(
    {
        S.PRICED: frozenset({S.STOCK_RESERVED, S.COMPENSATING}),
        S.STOCK_RESERVED: frozenset({S.COUPON_RESERVED, S.COMPENSATING}),
        # 6b: through WALLET_DEBITED only when the order has a wallet part (no extra step otherwise)
        S.COUPON_RESERVED: frozenset({S.WALLET_DEBITED, S.ORDER_PLACED, S.PAYMENT_PENDING, S.COMPENSATING}),
        S.WALLET_DEBITED: frozenset({S.ORDER_PLACED, S.PAYMENT_PENDING, S.COMPENSATING}),
        S.PAYMENT_PENDING: frozenset({S.PAYMENT_CAPTURED, S.COMPENSATING}),
        S.PAYMENT_CAPTURED: frozenset({S.ORDER_PLACED}),
        S.ORDER_PLACED: frozenset({S.COMPLETED}),
        S.COMPENSATING: frozenset({S.FAILED}),
        S.COMPLETED: frozenset(),
        S.FAILED: frozenset(),
    }
)
TERMINAL_SAGA_STATES: frozenset[SagaState] = frozenset(s for s, nxt in SAGA_TRANSITIONS.items() if not nxt)
COMPENSABLE_SAGA_STATES: frozenset[SagaState] = frozenset(
    s for s, nxt in SAGA_TRANSITIONS.items() if S.COMPENSATING in nxt
)
# Waiting on the outside world (no runner step leaves it); the payment event or the reconciliation does.
PARKED_SAGA_STATES: frozenset[SagaState] = frozenset({S.PAYMENT_PENDING})
# The generic deadline compensates only these (a pending payment is reconciled with the gateway first).
DEADLINE_SAGA_STATES: frozenset[SagaState] = COMPENSABLE_SAGA_STATES - PARKED_SAGA_STATES


class SagaFailure(StrEnum):
    """Why a checkout saga was compensated (mapped to the client's error code)."""

    COUPON_LIMIT_REACHED = "COUPON_LIMIT_REACHED"  # the last use went to someone else between pricing and reserve
    COUPON_INVALID = "COUPON_INVALID"  # the coupon was deactivated / deleted between pricing and reserve
    COUPON_EXPIRED = "COUPON_EXPIRED"
    CART_CHANGED = "CART_CHANGED"  # the cart was edited (version moved) between pricing and placing
    OUT_OF_STOCK = "OUT_OF_STOCK"  # Phase 8
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"  # the recovery job gave up on a saga stuck before ORDER_PLACED
    PAYMENT_FAILED = "PAYMENT_FAILED"  # the gateway declined / the customer abandoned with a failure (5b-2)
    PAYMENT_TIMEOUT = "PAYMENT_TIMEOUT"  # no outcome within PAYMENT_TIMEOUT_S and the gateway confirms none (5b-2)
    PAYMENT_GATEWAY_UNAVAILABLE = "PAYMENT_GATEWAY_UNAVAILABLE"  # the intent could not be created (breaker open)
    INSUFFICIENT_WALLET_BALANCE = "INSUFFICIENT_WALLET_BALANCE"  # 6b: the wallet was spent between pricing and debit


class IdempotencyStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"


class IdempotencyScope(StrEnum):
    """Which endpoint a key belongs to (unique per customer AND scope; 9c-1: per staff user, scope AND subject)."""

    CHECKOUT = "checkout"
    # 5c: every order mutation (modify / cancel) shares ONE key space per customer; the request hash covers the
    # operation AND the order id, so a key reused on another operation or order is IDEMPOTENCY_KEY_REUSED (409).
    ORDER = "order"
    WALLET = "wallet"  # 6b: wallet top-ups
    # 9c-1: staff keys (admin_user_id + subject = the rider): a COD cash deposit at the counter
    RIDER_CASH = "rider_cash"
    # 9c-2a: rider adjustments (subject = the rider for a request, the adjustment for its approve / reject)
    RIDER_PAY = "rider_pay"


class PaymentGatewayName(StrEnum):
    """Which PaymentGateway adapter is configured (Phase 6 adds real providers behind the same port)."""

    MOCK = "mock"  # dev / test: the simulated provider (refused in prod)
    DISABLED = "disabled"  # no provider configured: ONLINE checkout answers PAYMENT_METHOD_UNAVAILABLE (COD only)
    RAZORPAY = "razorpay"  # 6a: the real provider (Adapter over its REST API), cloud family only


class InfraFamily(StrEnum):
    """
    6a: which FAMILY of infrastructure adapters InfraFactory builds (Abstract Factory). The members of a family must
    match each other (a mock payment gateway next to real SES would mix test and live side effects).
    """

    LOCAL = "local"  # dev / test: mock gateway (or none, or Razorpay TEST mode), mock-mailbox SMS / email, SeaweedFS
    CLOUD = "cloud"  # staging / prod: Razorpay (or none), real SMS / email providers, AWS S3


# 6a: which gateways each family may build (Settings refuses any other combination). Razorpay in the LOCAL family
# only with TEST-mode keys (`rzp_test_...`: Razorpay's sandbox, no real money), for development against the real API.
RAZORPAY_TEST_KEY_PREFIX = "rzp_test_"
FAMILY_GATEWAYS: dict[InfraFamily, frozenset[PaymentGatewayName]] = {
    InfraFamily.LOCAL: frozenset({PaymentGatewayName.MOCK, PaymentGatewayName.DISABLED, PaymentGatewayName.RAZORPAY}),
    InfraFamily.CLOUD: frozenset({PaymentGatewayName.RAZORPAY, PaymentGatewayName.DISABLED}),
}


class RefundStatus(StrEnum):
    """6a refunds: REQUESTED -> PROCESSING -> SUCCEEDED | FAILED (FAILED gives the amount back to refund_due)."""

    REQUESTED = "REQUESTED"
    PROCESSING = "PROCESSING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class RefundKind(StrEnum):
    ORDER = "ORDER"  # an order's refund_due (after a modify or a cancel), keyed (order_id, order version)
    LATE_CAPTURE = "LATE_CAPTURE"  # money captured after the checkout gave up (needs_refund), keyed by intent


class PaymentEventType(StrEnum):
    """Events on foodapp.payments.events.v1 (the provider's notification, as our webhook handler records it)."""

    CAPTURED = "PaymentCaptured"
    FAILED = "PaymentFailed"
