"""
PURPOSE:    The wallet side of ports other modules defined first: SqlWalletPort (customers.ports.WalletPort): an
            account with a wallet balance cannot be deleted (its money would be orphaned).
LAYER:      modules / wallet (adapters)
DEPENDS ON: wallet.models
USED BY:    customers.ports.deletion_ports
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.wallet.models import WalletAccount


class SqlWalletPort:
    """WalletPort over the stored balance. PERF: uq_wallet_accounts_customer."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def balance_paise(self, customer_id: uuid.UUID) -> int:
        value = await self.session.scalar(
            select(WalletAccount.balance_paise).where(WalletAccount.customer_id == customer_id)
        )
        return int(value or 0)
