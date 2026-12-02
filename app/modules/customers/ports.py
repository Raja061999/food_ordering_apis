"""
PURPOSE:    Ports the account-deletion use case consults BEFORE deleting: open orders (real since 5b:
            orders.ports.SqlOrderPort) and wallet balance (Phase 6; "none" until then). A test proves both are
            consulted.
LAYER:      modules / customers (ports)
DEPENDS ON: SQLAlchemy session type; orders.ports (imported lazily)
USED BY:    modules.customers.profile_service; 5b / 6 provide real adapters

HOW TO EXTEND: 6b: WalletPort = wallet.ports.SqlWalletPort (the stored balance), wired in `deletion_ports()`.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class OrderPort(Protocol):
    async def has_open_orders(self, customer_id: uuid.UUID) -> bool: ...


class WalletPort(Protocol):
    async def balance_paise(self, customer_id: uuid.UUID) -> int: ...


class NoOpenOrders:
    """A customer with no open orders (tests)."""

    async def has_open_orders(self, customer_id: uuid.UUID) -> bool:
        return False


class NoWallet:
    """No wallet (kept for tests that isolate the order port; 6b: SqlWalletPort is the real one)."""

    async def balance_paise(self, customer_id: uuid.UUID) -> int:
        return 0


def deletion_ports(session: AsyncSession) -> tuple[OrderPort, WalletPort]:
    """The ports account deletion consults, on the deletion's own session (module-level so tests can substitute)."""
    from app.modules.orders.ports import SqlOrderPort  # noqa: PLC0415 - orders depends on customers' tables, not code
    from app.modules.wallet.ports import SqlWalletPort  # noqa: PLC0415 - wallet depends on customers' tables, not code

    return SqlOrderPort(session), SqlWalletPort(session)
