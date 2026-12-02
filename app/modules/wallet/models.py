"""
PURPOSE:    The wallet ledger (6b, ADR 0028): wallet_accounts (one per customer + the system accounts),
            ledger_entries + ledger_lines (IMMUTABLE double entry: lines of an entry sum to 0), wallet_topups and
            wallet_adjustments (maker-checker).
LAYER:      modules / wallet (persistence)
DEPENDS ON: common.base.models, static_data.wallet
USED BY:    modules.wallet (ledger, service, topups, adjustments, reconciliation), checkout (wallet step), refunds,
            migration 0025

RULES (enforced by the DATABASE, not only by the code):
  - ledger_entries / ledger_lines are append-only: a trigger refuses UPDATE and DELETE.
  - an entry's lines sum to 0: a DEFERRED constraint trigger checks it at COMMIT (an unbalanced entry cannot exist).
  - a customer account's balance >= 0 (CHECK), and it equals the sum of its lines (reconciliation job, alerted).
  - the idempotency key of an entry is UNIQUE: posting the same business event twice is impossible.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.wallet import AccountKind, AdjustmentStatus, EntryKind, SystemAccount, TopupStatus

_KIND = "kind IN ('" + "', '".join(AccountKind) + "')"
_CODE = "code IS NULL OR code IN ('" + "', '".join(SystemAccount) + "')"
_ENTRY_KIND = "kind IN ('" + "', '".join(EntryKind) + "')"
_TOPUP = "status IN ('" + "', '".join(TopupStatus) + "')"
_ADJ = "status IN ('" + "', '".join(AdjustmentStatus) + "')"


class WalletAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A customer's wallet (balance stored, row-locked to change) or a system account (balance derived)."""

    __tablename__ = "wallet_accounts"

    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id"), default=None)
    code: Mapped[str | None] = mapped_column(String(24), default=None)
    balance_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint(_KIND, name="kind"),
        CheckConstraint(_CODE, name="code"),
        CheckConstraint(
            "(kind = 'CUSTOMER') = (customer_id IS NOT NULL) AND (kind = 'SYSTEM') = (code IS NOT NULL)",
            name="owner",
        ),
        # RULE: a wallet never goes negative; system accounts store no balance (derived from their lines)
        CheckConstraint("kind <> 'CUSTOMER' OR balance_paise >= 0", name="balance_not_negative"),
        CheckConstraint("kind <> 'SYSTEM' OR balance_paise = 0", name="system_balance_unstored"),
        Index(
            "uq_wallet_accounts_customer", "customer_id", unique=True, postgresql_where=text("customer_id IS NOT NULL")
        ),
        Index("uq_wallet_accounts_code", "code", unique=True, postgresql_where=text("code IS NOT NULL")),
    )


class LedgerEntry(UUIDPrimaryKeyMixin, Base):
    """One business event that moved money (append-only)."""

    __tablename__ = "ledger_entries"

    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # the customer-side movement, absolute
    reference_type: Mapped[str] = mapped_column(String(24), nullable=False)  # checkout_saga | order | topup | ...
    reference_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    actor_type: Mapped[str] = mapped_column(String(12), nullable=False)  # CUSTOMER | ADMIN | SYSTEM
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    memo: Mapped[str | None] = mapped_column(String(200), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_ENTRY_KIND, name="kind"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        # RULE: the same business event is posted once (the key IS its identity)
        Index("uq_ledger_entries_idempotency_key", "idempotency_key", unique=True),
        # PERF: a customer's statement, newest first (keyset on (created_at, id))
        Index("ix_ledger_entries_customer_created", "customer_id", text("created_at DESC"), text("id DESC")),
        Index("ix_ledger_entries_reference", "reference_type", "reference_id"),
    )


class LedgerLine(UUIDPrimaryKeyMixin, Base):
    """One signed movement on one account (append-only). The lines of an entry sum to 0."""

    __tablename__ = "ledger_lines"

    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ledger_entries.id"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("wallet_accounts.id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("amount_paise <> 0", name="amount_nonzero"),
        Index("ix_ledger_lines_entry", "entry_id"),
        # PERF: an account's lines (reconciliation recount, statement of a system account)
        Index("ix_ledger_lines_account", "account_id", "created_at"),
    )


class WalletTopup(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A customer adding money through the payment gateway (an intent of purpose TOPUP)."""

    __tablename__ = "wallet_topups"

    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=TopupStatus.PENDING)
    entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ledger_entries.id"), default=None)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint(_TOPUP, name="status"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("(status = 'CREDITED') = (entry_id IS NOT NULL)", name="credited_has_entry"),
        Index("ix_wallet_topups_customer", "customer_id", "created_at"),
        # PERF: the reconciliation's work list (pending only)
        Index("ix_wallet_topups_pending", "expires_at", postgresql_where=text("status = 'PENDING'")),
    )


class WalletAdjustment(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A staff credit (+) or debit (-) of a wallet: requested by one person, approved by ANOTHER (maker-checker)."""

    __tablename__ = "wallet_adjustments"

    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # signed: + credit, - debit
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=AdjustmentStatus.REQUESTED)
    requested_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)
    entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ledger_entries.id"), default=None)

    __table_args__ = (
        CheckConstraint(_ADJ, name="status"),
        CheckConstraint("amount_paise <> 0", name="amount_nonzero"),
        # RULE: maker-checker in the database too: the decider is never the requester
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="four_eyes"),
        CheckConstraint("(status = 'APPROVED') = (entry_id IS NOT NULL)", name="approved_has_entry"),
        Index("ix_wallet_adjustments_customer", "customer_id", "created_at"),
        Index("ix_wallet_adjustments_pending", "created_at", postgresql_where=text("status = 'REQUESTED'")),
    )
