"""
PURPOSE:    Wallet request / response schemas (6b): balance + statement, top-ups, staff adjustments.
LAYER:      modules / wallet (API contract)
DEPENDS ON: pydantic, wallet.models
USED BY:    wallet.router_customer, wallet.router_admin
SAFETY: requests forbid unknown fields; amounts are integer paise.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.modules.wallet.ledger import Movement
from app.modules.wallet.models import WalletAdjustment


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MovementOut(BaseModel):
    entry_id: uuid.UUID
    kind: str = Field(
        examples=["TOPUP"], description="TOPUP | ORDER_PAYMENT | ORDER_PAYMENT_REVERSAL | REFUND | ADJUSTMENT"
    )
    amount_paise: int = Field(description="Signed: + into the wallet, - out of it")
    reference_type: str
    reference_id: uuid.UUID
    memo: str | None
    created_at: datetime

    @classmethod
    def of(cls, m: Movement) -> MovementOut:
        return cls(
            entry_id=m.entry_id,
            kind=m.kind,
            amount_paise=m.amount_paise,
            reference_type=m.reference_type,
            reference_id=m.reference_id,
            memo=m.memo,
            created_at=m.created_at,
        )


class WalletOut(BaseModel):
    balance_paise: int
    movements: list[MovementOut]
    next_cursor: str | None = Field(description="Pass as `cursor` for older movements; null = last page")


class TopupIn(_Request):
    amount_paise: int = Field(gt=0, examples=[50_000], description="Bounds: WALLET_TOPUP_MIN_PAISE..MAX_PAISE")


class TopupPaymentOut(BaseModel):
    intent_id: uuid.UUID
    status: str
    pay_url: str
    expires_at: datetime


class TopupOut(BaseModel):
    topup_id: uuid.UUID
    amount_paise: int
    status: str = Field(examples=["PENDING"], description="PENDING | CREDITED | FAILED | EXPIRED")
    payment: TopupPaymentOut | None


class AdjustmentIn(_Request):
    amount_paise: int = Field(examples=[-5_000], description="Signed: + credit, - debit (never 0)")
    reason: str = Field(min_length=5, max_length=200)


class DecisionIn(_Request):
    version: int = Field(ge=1, description="The adjustment version you reviewed (stale -> 409)")


class AdjustmentOut(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    amount_paise: int
    reason: str
    status: str
    requested_by: uuid.UUID
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    entry_id: uuid.UUID | None
    version: int
    created_at: datetime

    @classmethod
    def of(cls, row: WalletAdjustment) -> AdjustmentOut:
        return cls.model_validate(row, from_attributes=True)
