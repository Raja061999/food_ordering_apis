"""
PURPOSE:    Staff credits / debits of a customer's wallet with maker-checker approval (6b, ADR 0028, SPEC "admin
            credit/debit with approval"): one person REQUESTS (`wallet:adjust_request`), ANOTHER approves or rejects
            (`wallet:adjust_approve`). Approval posts one ADJUSTMENT ledger entry (key `adjustment:<id>`).
LAYER:      modules / wallet (application)
DEPENDS ON: wallet (ledger, models), audit (@audit_log), core
USED BY:    wallet.router_admin

RULES:
  - Four eyes: the decider is never the requester (403 ADJUSTMENT_SELF_APPROVAL here; CHECK four_eyes in the DB).
  - Every adjustment needs approval, whatever the amount (approved D4); |amount| <= WALLET_ADJUSTMENT_MAX_PAISE.
  - A decided adjustment cannot be decided again (409 ADJUSTMENT_NOT_PENDING); `version` makes a stale screen 409.
  - A debit the wallet cannot cover is refused at approval (409 INSUFFICIENT_WALLET_BALANCE), nothing written.
  - Every write is audited (@audit_log: the audit row and the change commit together).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select

from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.wallet import AdjustmentStatus, EntryKind
from app.core.container import AppContainer
from app.core.exceptions import AppError, ConflictError, InvalidInputError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.customers.models import Customer
from app.modules.wallet.ledger import Ledger
from app.modules.wallet.models import WalletAdjustment


class SelfApprovalError(AppError):
    code = ErrorCode.ADJUSTMENT_SELF_APPROVAL


class AdjustmentNotPendingError(ConflictError):
    code = ErrorCode.ADJUSTMENT_NOT_PENDING


class StaleAdjustmentError(ConflictError):
    code = ErrorCode.STALE_VERSION


class WalletAdjustmentService:
    """Request / approve / reject staff adjustments (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor

    async def _snapshot(self, adjustment_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(WalletAdjustment, adjustment_id, populate_existing=True)
        if row is None:
            return None
        return {"status": row.status, "amount_paise": row.amount_paise, "decided_by": row.decided_by}

    @audit_log("wallet.adjustment.request", entity="wallet_adjustment", entity_arg=None, snapshot="_snapshot")
    async def request(self, *, customer_id: uuid.UUID, amount_paise: int, reason: str) -> WalletAdjustment:
        if amount_paise == 0 or abs(amount_paise) > self.settings.WALLET_ADJUSTMENT_MAX_PAISE:
            raise InvalidInputError(
                f"An adjustment is a non-zero amount of at most {self.settings.WALLET_ADJUSTMENT_MAX_PAISE} paise."
            )
        customer = await self.uow.session.get(Customer, customer_id)
        if customer is None or customer.deleted_at is not None:
            raise NotFoundError("Customer not found")
        row = WalletAdjustment(
            customer_id=customer_id,
            amount_paise=amount_paise,
            reason=reason,
            status=AdjustmentStatus.REQUESTED,
            requested_by=self.actor.subject_id,
        )
        self.uow.session.add(row)
        await self.uow.session.flush()
        return row

    async def _decidable(self, adjustment_id: uuid.UUID, version: int) -> WalletAdjustment:
        row = (
            await self.uow.session.scalars(
                select(WalletAdjustment)
                .where(WalletAdjustment.id == adjustment_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Adjustment not found")
        if row.status != AdjustmentStatus.REQUESTED:
            raise AdjustmentNotPendingError(f"This adjustment is {row.status}.")
        if row.version != version:
            raise StaleAdjustmentError("The adjustment changed meanwhile. Reload it and retry.")
        if row.requested_by == self.actor.subject_id:
            raise SelfApprovalError()  # four eyes (the DB CHECK would refuse it too)
        return row

    @audit_log(
        "wallet.adjustment.approve", entity="wallet_adjustment", entity_arg="adjustment_id", snapshot="_snapshot"
    )
    async def approve(self, *, adjustment_id: uuid.UUID, version: int) -> WalletAdjustment:
        row = await self._decidable(adjustment_id, version)
        posted = await Ledger(
            self.uow.session, self.settings
        ).post(  # LOCK (last): the wallet row
            EntryKind.ADJUSTMENT,
            row.customer_id,
            row.amount_paise,
            key=f"adjustment:{row.id}",
            reference_type="wallet_adjustment",
            reference_id=row.id,
            actor_type="ADMIN",
            actor_id=self.actor.subject_id,
            memo=row.reason[:200],
            max_balance_paise=self.settings.WALLET_MAX_BALANCE_PAISE,
        )
        row.status = AdjustmentStatus.APPROVED
        row.decided_by = self.actor.subject_id
        row.decided_at = func.now()
        row.entry_id = posted.entry_id
        await self.uow.session.flush()
        return row

    @audit_log("wallet.adjustment.reject", entity="wallet_adjustment", entity_arg="adjustment_id", snapshot="_snapshot")
    async def reject(self, *, adjustment_id: uuid.UUID, version: int) -> WalletAdjustment:
        row = await self._decidable(adjustment_id, version)
        row.status = AdjustmentStatus.REJECTED
        row.decided_by = self.actor.subject_id
        row.decided_at = func.now()
        await self.uow.session.flush()
        return row

    async def pending(self, *, limit: int) -> list[WalletAdjustment]:
        """PERF: ix_wallet_adjustments_pending (partial: REQUESTED only)."""
        stmt = (
            select(WalletAdjustment)
            .where(WalletAdjustment.status == AdjustmentStatus.REQUESTED)
            .order_by(WalletAdjustment.created_at)
            .limit(limit)
        )
        return list((await self.uow.session.scalars(stmt)).all())
