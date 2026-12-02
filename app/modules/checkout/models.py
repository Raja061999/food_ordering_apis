"""
PURPOSE:    checkout_sagas (the saga_state table: one row per checkout attempt, its current state, what it holds and
            the frozen price it was started with) and idempotency_keys (key + request hash + stored response).
LAYER:      modules / checkout (persistence)
DEPENDS ON: common.base.models, static_data.checkout
USED BY:    modules.checkout (saga, states, facade, idempotency, recovery), migration 0019

RULES:
  - A saga row is advanced ONLY under `SELECT ... FOR UPDATE` and only along SAGA_TRANSITIONS (`state` CHECK + the
    State classes); every step commits its effect AND the new state in ONE transaction.
  - An idempotency key is unique per (customer, scope, key); it is inserted in the SAME transaction as its saga, so a
    key never exists without the work it names (and never the other way round).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.checkout import (
    TERMINAL_SAGA_STATES,
    IdempotencyScope,
    IdempotencyStatus,
    SagaFailure,
    SagaState,
)
from app.modules.cart.models import Cart  # noqa: F401 - FK target (checkout_sagas.cart_id) in every process's metadata

_STATE = "state IN ('" + "', '".join(SagaState) + "')"
_FAILURE = "failure IS NULL OR failure IN ('" + "', '".join(SagaFailure) + "')"
_LIVE = "state NOT IN ('" + "', '".join(sorted(TERMINAL_SAGA_STATES)) + "')"
_IDEM_STATUS = "status IN ('" + "', '".join(IdempotencyStatus) + "')"
_SCOPE = "scope IN ('" + "', '".join(IdempotencyScope) + "')"


class CheckoutSaga(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One checkout attempt, orchestrated step by step (ADR 0011)."""

    __tablename__ = "checkout_sagas"

    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), nullable=False)
    cart_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("carts.id", ondelete="SET NULL"), nullable=True)
    cart_version: Mapped[int] = mapped_column(nullable=False)  # the cart version it was priced at
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)  # steps tried (incl. retries)
    failure: Mapped[str | None] = mapped_column(String(32), default=None)  # 24 until 0021 (PAYMENT_GATEWAY_...)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)  # error type + step, never PII
    payment_method: Mapped[str] = mapped_column(String(8), nullable=False)
    # what the saga holds (for compensation) and produced
    coupon_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    coupon_redemption_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    stock_hold_id: Mapped[str | None] = mapped_column(String(64), default=None)
    order_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    # 6b: the wallet part of the payment (decided at pricing, debited by the WALLET step, reversed on compensation)
    wallet_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    wallet_entry_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    # the frozen inputs of the order: PricingOut + the address / customer snapshot taken at pricing
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    pricing_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(nullable=False)  # recovery compensates after this (if not placed)

    __table_args__ = (
        CheckConstraint(_STATE, name="state"),
        CheckConstraint(_FAILURE, name="failure"),
        # the reason is set when compensation STARTS (COMPENSATING) and kept on FAILED; nothing else carries one
        CheckConstraint(
            "(state <> 'FAILED' OR failure IS NOT NULL) AND (failure IS NULL OR state IN ('COMPENSATING', 'FAILED'))",
            name="failed_has_reason",
        ),
        CheckConstraint("(state IN ('ORDER_PLACED', 'COMPLETED')) = (order_id IS NOT NULL)", name="placed_has_order"),
        # PERF: the recovery job's work list: LIVE sagas by age (partial: terminal rows never enter it).
        Index("ix_checkout_sagas_live", "updated_at", postgresql_where=text(_LIVE)),
        # PERF + FK: a customer's sagas (GET /checkout/{id} is by PK + owner; account deletion).
        Index("ix_checkout_sagas_customer", "customer_id"),
        # RULE (5b-2): ONE live checkout per customer. An ONLINE saga waits minutes for its payment; a second checkout
        # of the same cart meanwhile could charge twice. The facade answers 409 CHECKOUT_IN_PROGRESS on a conflict.
        Index("uq_checkout_sagas_customer_live", "customer_id", unique=True, postgresql_where=text(_LIVE)),
        # FK: `retention.carts` hard-deletes old carts and ON DELETE SET NULL looks sagas up by cart (partial: small).
        Index("ix_checkout_sagas_cart", "cart_id", postgresql_where=text("cart_id IS NOT NULL")),
    )


class IdempotencyKey(UUIDPrimaryKeyMixin, Base):
    """`Idempotency-Key` header store (SPEC 2.7): key + request hash + response, per customer and endpoint."""

    __tablename__ = "idempotency_keys"

    # exactly one owner: a customer (checkout / order / wallet) or, 9c-1, a staff user (rider_cash)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), nullable=True)
    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="CASCADE"), default=None
    )
    subject_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # 9c-1: what the staff key is about (a rider)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)  # checkout | order (5c) | wallet | rider_cash
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 of the canonical request body
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # the saga it started / the order operation (5c)
    response_status: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint(_IDEM_STATUS, name="status"),
        CheckConstraint(_SCOPE, name="scope"),
        CheckConstraint("(status = 'COMPLETED') = (response_status IS NOT NULL)", name="completed_has_response"),
        CheckConstraint("(customer_id IS NULL) <> (admin_user_id IS NULL)", name="one_owner"),
        # RULE + PERF: one key per customer and endpoint; the lookup of every keyed request.
        Index("uq_idempotency_keys_customer_scope_key", "customer_id", "scope", "key", unique=True),
        # RULE + PERF (9c-1): one key per staff user, endpoint and subject (the same key for another rider is fine).
        Index(
            "uq_idempotency_keys_admin_scope_subject_key",
            "admin_user_id",
            "scope",
            "subject_id",
            "key",
            unique=True,
            postgresql_where=text("admin_user_id IS NOT NULL"),
        ),
        # RULE + PERF: one key per saga; every checkout's final read + the saga's last step look it up BY SAGA.
        Index("uq_idempotency_keys_resource", "resource_id", unique=True),
    )
