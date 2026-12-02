"""
PURPOSE:    Wallet reads for the customer and staff (6b): balance + statement (keyset pages, newest first).
LAYER:      modules / wallet (application)
DEPENDS ON: wallet.ledger, wallet.schemas
USED BY:    wallet.router_customer, wallet.router_admin
"""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import datetime

import orjson
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import InvalidInputError
from app.modules.wallet.ledger import Ledger
from app.modules.wallet.schemas import MovementOut, WalletOut

PAGE_MAX = 100


def _encode(created_at: datetime, entry_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(orjson.dumps([created_at.isoformat(), str(entry_id)])).decode().rstrip("=")


def _decode(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = orjson.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return datetime.fromisoformat(raw[0]), uuid.UUID(raw[1])
    except (binascii.Error, ValueError, TypeError, IndexError, orjson.JSONDecodeError):
        raise InvalidInputError("Invalid cursor") from None


async def wallet_view(
    session: AsyncSession, settings: Settings, customer_id: uuid.UUID, *, limit: int, cursor: str | None
) -> WalletOut:
    ledger = Ledger(session, settings)
    size = max(1, min(limit, PAGE_MAX))
    moves = await ledger.statement(customer_id, limit=size + 1, before=_decode(cursor) if cursor else None)
    more = len(moves) > size
    moves = moves[:size]
    return WalletOut(
        balance_paise=await ledger.balance(customer_id),
        movements=[MovementOut.of(m) for m in moves],
        next_cursor=_encode(moves[-1].created_at, moves[-1].entry_id) if more and moves else None,
    )
