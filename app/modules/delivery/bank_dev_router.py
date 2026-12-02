"""
PURPOSE:    The SIMULATED payout bank's switches, for dev / test / demos (9c-2b-2, ADR 0046):
              PUT  /debug/mock-bank/control                         outage / latency / refusals / PENDING / lost answers
              POST /debug/mock-bank/riders/{rider_id}/close-account the rider's registered account is closed at the
                                                                    bank (the next transfer to it FAILS: ACCOUNT_CLOSED)
              POST /debug/mock-bank/transfers/settle                every PENDING transfer settles (PROCESSED / FAILED);
                                                                    the delivery.payouts_send job then reads the answer
            Every switch changes the BANK's state only; our side learns it the way it would from a real bank.
LAYER:      modules / delivery (HTTP, dev only)
DEPENDS ON: delivery.models (the simulated bank's tables, rider_payout_accounts)
USED BY:    app.api.dev_tools.register_dev_tools (ONLY dev/test AND the local infrastructure family; the cloud family
            has no simulated bank, and prod refuses the local family)
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, update

from app.core.exceptions import NotFoundError
from app.core.responses import ok
from app.modules.delivery.models import MockBankBeneficiary, MockBankControl, MockBankTransfer, RiderPayoutAccount

router = APIRouter(prefix="/debug/mock-bank", tags=["Dev - Mock payout bank"])


class BankControlBody(BaseModel):
    down: bool = Field(default=False, description="Every bank call fails (an outage)")
    latency_ms: int = Field(default=0, ge=0, le=60_000, description="Added to every bank call")
    reject_accounts: bool = Field(default=False, description="Beneficiary registrations are refused (INVALID_ACCOUNT)")
    fail_transfers: bool = Field(default=False, description="Transfers are refused (TRANSFER_REFUSED)")
    hold_pending: bool = Field(default=False, description="Transfers stay PENDING until /transfers/settle")
    lose_answers: bool = Field(default=False, description="The transfer is made, then the answer is lost (timeout)")


class SettleBody(BaseModel):
    outcome: Literal["PROCESSED", "FAILED"] = Field(default="PROCESSED", description="How PENDING transfers end")


def _factory(request: Request) -> Any:
    return request.state.container.session_factory


@router.put("/control", summary="Mock bank: switches", operation_id="dev_mock_bank_control")
async def control(body: BankControlBody, request: Request) -> dict[str, Any]:
    """Kill, slow or misbehave the simulated bank for demos and chaos tests."""
    async with _factory(request)() as session, session.begin():
        row = await session.get(MockBankControl, 1)
        if row is None:
            session.add(MockBankControl(id=1, **body.model_dump()))
        else:
            for name, value in body.model_dump().items():
                setattr(row, name, value)
    return ok(body.model_dump())


@router.post(
    "/riders/{rider_id}/close-account", summary="Mock bank: close an account", operation_id="dev_mock_bank_close"
)
async def close_account(rider_id: uuid.UUID, request: Request) -> dict[str, Any]:
    """The rider's registered account is closed AT THE BANK: the next transfer to it fails (ACCOUNT_CLOSED)."""
    async with _factory(request)() as session, session.begin():
        account = await session.get(RiderPayoutAccount, rider_id)
        if account is None or account.beneficiary_ref is None:
            raise NotFoundError("This rider has no registered payout account")
        await session.execute(
            update(MockBankBeneficiary).where(MockBankBeneficiary.ref == account.beneficiary_ref).values(closed=True)
        )
    return ok({"rider_id": str(rider_id), "closed": True})


@router.post("/transfers/settle", summary="Mock bank: settle PENDING", operation_id="dev_mock_bank_settle")
async def settle_pending(body: SettleBody, request: Request) -> dict[str, Any]:
    """Every PENDING transfer becomes PROCESSED (or FAILED); the payouts_send job reads the answers."""
    failure = "RETURNED" if body.outcome == "FAILED" else None
    async with _factory(request)() as session, session.begin():
        result = await session.execute(
            update(MockBankTransfer)
            .where(MockBankTransfer.status == "PENDING")
            .values(status=body.outcome, failure_code=failure, updated_at=func.now())
            .returning(MockBankTransfer.ref)
        )
        refs = [r[0] for r in result.all()]
    return ok({"settled": len(refs), "outcome": body.outcome})
