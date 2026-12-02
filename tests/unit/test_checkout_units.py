"""Checkout pure parts: the saga transition table vs the State handlers, the Builder refusing an incomplete order,
the request hash (key order never matters) and the failure -> error-code map."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import String

from app.common.static_data.cancellation_reasons import CancellationReason
from app.common.static_data.checkout import (
    COMPENSABLE_SAGA_STATES,
    DEADLINE_SAGA_STATES,
    PARKED_SAGA_STATES,
    SAGA_TRANSITIONS,
    TERMINAL_SAGA_STATES,
    IdempotencyScope,
    PaymentGatewayName,
    SagaFailure,
    SagaState,
)
from app.common.static_data.coupons import ReleaseReason
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import PaymentMethod, PaymentStatus
from app.common.static_data.wallet import (
    AccountKind,
    AdjustmentStatus,
    EntryKind,
    IntentPurpose,
    RefundDestination,
    SystemAccount,
    TopupStatus,
)
from app.modules.checkout.idempotency import request_hash
from app.modules.checkout.models import CheckoutSaga, IdempotencyKey
from app.modules.checkout.states import FAILURE_CODES, HANDLERS, failure_answer
from app.modules.coupons.models import CouponRedemption
from app.modules.orders.builder import IncompleteOrderError, OrderBuilder
from app.modules.orders.models import Order
from app.modules.payments.models import PaymentIntent, Refund
from app.modules.wallet.models import LedgerEntry, WalletAccount, WalletAdjustment, WalletTopup


def test_every_live_state_has_exactly_one_handler() -> None:
    # PAYMENT_PENDING is PARKED: no runner step leaves it (the payment event / the reconciliation does)
    assert set(HANDLERS) == set(SagaState) - TERMINAL_SAGA_STATES - PARKED_SAGA_STATES
    assert {SagaState.COMPLETED, SagaState.FAILED} == TERMINAL_SAGA_STATES
    assert {SagaState.PAYMENT_PENDING} == PARKED_SAGA_STATES


def test_neither_a_capture_nor_a_placed_order_ever_compensates() -> None:
    for forward_only in (SagaState.PAYMENT_CAPTURED, SagaState.ORDER_PLACED):
        assert forward_only not in COMPENSABLE_SAGA_STATES
    assert SAGA_TRANSITIONS[SagaState.PAYMENT_CAPTURED] == {SagaState.ORDER_PLACED}
    assert SAGA_TRANSITIONS[SagaState.ORDER_PLACED] == {SagaState.COMPLETED}
    compensable = {
        SagaState.PRICED,
        SagaState.STOCK_RESERVED,
        SagaState.COUPON_RESERVED,
        SagaState.WALLET_DEBITED,  # 6b: the wallet debit is reversed by the compensation
        SagaState.PAYMENT_PENDING,
    }
    assert compensable == COMPENSABLE_SAGA_STATES
    # the generic deadline never compensates a pending payment: it is reconciled with the provider first
    assert COMPENSABLE_SAGA_STATES - {SagaState.PAYMENT_PENDING} == DEADLINE_SAGA_STATES


def test_every_failure_maps_to_an_error_answer() -> None:
    assert set(FAILURE_CODES) == set(SagaFailure)
    status, body = failure_answer(SagaFailure.CART_CHANGED)
    assert status == 409 and body["errors"][0]["code"] == "CART_CHANGED" and body["success"] is False


def test_builder_refuses_an_incomplete_order() -> None:
    with pytest.raises(IncompleteOrderError, match="missing: customer, address, outlet, pricing, payment_method, saga"):
        OrderBuilder(uuid.uuid4()).build()


def test_request_hash_ignores_key_order_but_not_values() -> None:
    a = request_hash(IdempotencyScope.CHECKOUT, {"payment_method": "COD", "pricing_hash": "x", "address_id": None})
    b = request_hash(IdempotencyScope.CHECKOUT, {"address_id": None, "pricing_hash": "x", "payment_method": "COD"})
    c = request_hash(IdempotencyScope.CHECKOUT, {"address_id": None, "pricing_hash": "y", "payment_method": "COD"})
    assert a == b != c


def test_every_enum_value_fits_its_column() -> None:
    """A value longer than its column fails a WRITE at runtime (found: PAYMENT_GATEWAY_UNAVAILABLE = 27 > 24)."""
    pairs = [
        (CheckoutSaga.__table__.c.state, SagaState),
        (CheckoutSaga.__table__.c.failure, SagaFailure),
        (CheckoutSaga.__table__.c.payment_method, PaymentMethod),
        (PaymentIntent.__table__.c.status, PaymentStatus),
        (PaymentIntent.__table__.c.gateway, PaymentGatewayName),
        (Order.__table__.c.status, OrderStatus),
        (Order.__table__.c.payment_status, PaymentStatus),
        (Order.__table__.c.payment_method, PaymentMethod),
        (Order.__table__.c.cancel_reason, CancellationReason),  # 5c
        (CouponRedemption.__table__.c.release_reason, ReleaseReason),  # 5c: ORDER_CANCELLED / COUPON_DROPPED
        (IdempotencyKey.__table__.c.scope, IdempotencyScope),  # 5c: order; 6b: wallet
        (WalletAccount.__table__.c.kind, AccountKind),  # 6b
        (WalletAccount.__table__.c.code, SystemAccount),
        (LedgerEntry.__table__.c.kind, EntryKind),
        (WalletTopup.__table__.c.status, TopupStatus),
        (WalletAdjustment.__table__.c.status, AdjustmentStatus),
        (Refund.__table__.c.destination, RefundDestination),
        (PaymentIntent.__table__.c.purpose, IntentPurpose),
    ]
    for column, enum in pairs:
        assert isinstance(column.type, String) and column.type.length is not None, column
        longest = max(enum, key=len)
        assert len(longest) <= column.type.length, f"{column}: {longest} ({len(longest)}) > {column.type.length}"
