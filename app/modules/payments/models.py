"""
PURPOSE:    payment_intents (OUR record of one payment attempt of a checkout saga), refunds (6a: money going back,
            one row per (order, order version) or per late capture), payment_webhook_events (6a: provider event ids
            already seen: replay protection) and the mock provider's own state (mock_gateway_payments,
            mock_gateway_refunds, mock_gateway_control), kept apart on purpose: the mock is "the outside world", so
            the code only ever learns about it through the PaymentGateway port and its notifications.
LAYER:      modules / payments (persistence)
DEPENDS ON: common.base.models, static_data (payment_methods, checkout)
USED BY:    payments (gateway, service, consumer, dev router, refunds, webhooks), checkout.states,
            migrations 0021 / 0024

RULES:
  - One intent per saga (UNIQUE checkout_saga_id): creating it is idempotent (the gateway key is the saga id).
  - `status` only moves CREATED/PENDING -> CAPTURED | FAILED | VOIDED; a capture reported AFTER the saga gave up
    keeps CAPTURED and sets `needs_refund` (refunded in Phase 6, alerted until then).
  - `trace_carrier` = the W3C trace context of the checkout request: the provider's notification continues THAT
    trace, so one checkout is one trace from the API to the consumer (SPEC 2.11).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.checkout import PaymentGatewayName, RefundKind, RefundStatus
from app.common.static_data.payment_methods import PaymentStatus
from app.common.static_data.wallet import IntentPurpose, RefundDestination

_STATUS = "status IN ('" + "', '".join(PaymentStatus) + "')"
_GATEWAY = "gateway IN ('" + "', '".join(PaymentGatewayName) + "')"
MOCK_STATUSES = ("REQUIRES_PAYMENT", "CAPTURED", "FAILED", "VOIDED")
_MOCK_STATUS = "status IN ('" + "', '".join(MOCK_STATUSES) + "')"
_REFUND_STATUS = "status IN ('" + "', '".join(RefundStatus) + "')"
_REFUND_KIND = "kind IN ('" + "', '".join(RefundKind) + "')"


class PaymentIntent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One payment attempt for one checkout saga (ONLINE)."""

    __tablename__ = "payment_intents"

    # 6b: what the intent pays for: a checkout saga, or a wallet top-up (exactly one of the two ids)
    purpose: Mapped[str] = mapped_column(
        String(10), nullable=False, default=IntentPurpose.CHECKOUT, server_default="CHECKOUT"
    )
    checkout_saga_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    wallet_topup_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    gateway: Mapped[str] = mapped_column(String(16), nullable=False)
    gateway_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    pay_url: Mapped[str] = mapped_column(String(300), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    needs_refund: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    failure_code: Mapped[str | None] = mapped_column(String(40), default=None)  # provider decline code
    trace_carrier: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    event_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    refunded_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")  # 6a

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint(_GATEWAY, name="gateway"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("refunded_paise >= 0 AND refunded_paise <= amount_paise", name="refunded_bounds"),
        CheckConstraint(
            "(purpose = 'CHECKOUT') = (checkout_saga_id IS NOT NULL)"
            " AND (purpose = 'TOPUP') = (wallet_topup_id IS NOT NULL)",
            name="purpose_target",
        ),
        Index(
            "uq_payment_intents_topup",
            "wallet_topup_id",
            unique=True,
            postgresql_where=text("wallet_topup_id IS NOT NULL"),
        ),
        CheckConstraint("NOT needs_refund OR status = 'CAPTURED'", name="refund_only_when_captured"),
        # RULE + PERF: one intent per saga (idempotent create; the consumer / reconciliation look it up by saga).
        Index("uq_payment_intents_saga", "checkout_saga_id", unique=True),
        # RULE + PERF: the provider's reference is unique per provider (its notification names it).
        Index("uq_payment_intents_gateway_ref", "gateway", "gateway_ref", unique=True),
        # PERF: captured-but-not-refunded payments (alert + Phase 6 refund queue): tiny partial index.
        Index("ix_payment_intents_needs_refund", "created_at", postgresql_where=text("needs_refund")),
        # FK index (customer's payments, account deletion checks in Phase 6).
        Index("ix_payment_intents_customer", "customer_id"),
    )


class MockGatewayPayment(Base):
    """The MOCK provider's own ledger ("their database"): only MockGateway and the dev router touch it."""

    __tablename__ = "mock_gateway_payments"

    ref: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="REQUIRES_PAYMENT")
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_MOCK_STATUS, name="status"),
        # the provider's own idempotency: the same key returns the same payment
        Index("uq_mock_gateway_payments_key", "idempotency_key", unique=True),
    )


class MockGatewayControl(Base):
    """One row: lets a demo / test "kill" the mock provider (down) or slow it (latency_ms)."""

    __tablename__ = "mock_gateway_control"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    down: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    refunds_fail: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")  # 6a

    __table_args__ = (CheckConstraint("id = 1", name="single_row"), CheckConstraint("latency_ms >= 0", name="latency"))


class Refund(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    Money going back to the customer (6a, ADR 0027). Created by the refund planner under the ORDER row lock (or the
    intent row lock for a late capture), issued by the refund job with the provider call OUTSIDE any transaction.
    The provider's own idempotency is the `idempotency_key` (mock: unique key; Razorpay: looked up in the payment's
    refunds by its notes before creating one), so a crash between the call and our commit never refunds twice.
    """

    __tablename__ = "refunds"

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # 6b: GATEWAY (back through the provider that took the money) or WALLET (a REFUND ledger entry, instant)
    destination: Mapped[str] = mapped_column(
        String(8), nullable=False, default=RefundDestination.GATEWAY, server_default="GATEWAY"
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), default=None)
    order_version: Mapped[int | None] = mapped_column(Integer, default=None)  # the order version it settles
    payment_intent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payment_intents.id"), default=None)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=RefundStatus.REQUESTED)
    provider_ref: Mapped[str | None] = mapped_column(String(64), default=None)
    failure_code: Mapped[str | None] = mapped_column(String(40), default=None)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    claimed_at: Mapped[datetime | None] = mapped_column(default=None)
    settled_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint(_REFUND_STATUS, name="status"),
        CheckConstraint(_REFUND_KIND, name="kind"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("(kind = 'ORDER') = (order_id IS NOT NULL AND order_version IS NOT NULL)", name="order_kind"),
        CheckConstraint("destination IN ('GATEWAY', 'WALLET')", name="destination"),
        CheckConstraint("destination <> 'GATEWAY' OR payment_intent_id IS NOT NULL", name="gateway_has_intent"),
        # RULE: one refund per (order, order version) / per late capture: the key IS the identity (also the
        # provider's idempotency key)
        Index("uq_refunds_idempotency_key", "idempotency_key", unique=True),
        # PERF: the refund job's work list: unfinished refunds only (partial, tiny)
        Index(
            "ix_refunds_open", "status", "claimed_at", postgresql_where=text("status IN ('REQUESTED', 'PROCESSING')")
        ),
        # PERF + FK: an order's refunds (order detail, verifier); the provider's refund reference (webhook)
        Index("ix_refunds_order", "order_id", postgresql_where=text("order_id IS NOT NULL")),
        Index("ix_refunds_intent", "payment_intent_id"),
        Index(
            "uq_refunds_provider_ref", "provider_ref", unique=True, postgresql_where=text("provider_ref IS NOT NULL")
        ),
    )


class PaymentWebhookEvent(Base):
    """A provider webhook event id already accepted (6a): the same event again is acknowledged and ignored."""

    __tablename__ = "payment_webhook_events"

    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    received_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        # PERF: retention prunes by age
        Index("ix_payment_webhook_events_received", "received_at"),
    )


class MockGatewayRefund(Base):
    """The MOCK provider's refunds ("their database"): idempotent on the key, like a real provider's."""

    __tablename__ = "mock_gateway_refunds"

    ref: Mapped[str] = mapped_column(String(64), primary_key=True)
    payment_ref: Mapped[str] = mapped_column(ForeignKey("mock_gateway_payments.ref"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('PROCESSED', 'FAILED')", name="status"),
        Index("uq_mock_gateway_refunds_key", "idempotency_key", unique=True),
        Index("ix_mock_gateway_refunds_payment", "payment_ref"),
    )
