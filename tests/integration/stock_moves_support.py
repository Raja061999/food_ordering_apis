"""
PURPOSE:    Shared setup for the Phase 8b-2 tests: a shop with two outlets (A = the shop's, B = its other outlet), an
            inventory manager at each, a kitchen manager at A, costed batches at A through a real purchase order (GRN),
            wastage and transfer calls, and the conservation check (what left the source = what reached the
            destination + the transit loss; or, cancelled, everything back in the source's batches).
LAYER:      tests
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx

from tests.conftest import DbApp
from tests.integration.cart_support import db_rows
from tests.integration.inventory_support import call, outlet_inv
from tests.integration.kitchen_support import Staff, staff
from tests.integration.purchasing_support import Buying, buying, line

_keys = itertools.count(1)


def tkey() -> str:
    return f"transfer-key-{next(_keys):06d}"


@dataclass
class Moves:
    b: Buying  # the shop, outlet A's buyer / approver, a supplier, chicken (FEFO) and rice (FIFO)
    a_kitchen: Staff  # KITCHEN_MANAGER at A (inventory:wastage, no inventory:transfer)
    b_manager: Staff  # INVENTORY_MANAGER at B

    @property
    def app(self) -> DbApp:
        return self.b.app

    @property
    def a(self) -> str:
        return self.b.outlet

    @property
    def other(self) -> str:
        return self.b.shop.other_outlet

    async def grn(self, item_id: str, qty: int, cost_paise: int, expires_on: date | None = None) -> str:
        """A costed batch at A: one pack of `qty` base units for `cost_paise`, through an approved PO. -> batch id."""
        po = await self.b.approved((item_id, 1, qty, cost_paise))
        extra = {"expires_on": expires_on.isoformat()} if expires_on else {}
        resp = await self.b.receive(po, line(po, item_id, 1, **extra))
        assert resp.status_code == 201, resp.text
        return str(resp.json()["data"]["lines"][0]["batch_id"])

    async def waste(
        self, item_id: str, qty: int, reason: str = "SPOILED", *, who: Staff | None = None, expect: int = 201, **kw: Any
    ) -> Any:
        url = f"{outlet_inv(self.a)}/stock/{item_id}/wastage"
        return await call(self.app, "POST", url, (who or self.a_kitchen).headers, expect, qty=qty, reason=reason, **kw)

    async def send(
        self, *lines: tuple[str, int], to: str | None = None, idem: str | None = None, who: Staff | None = None
    ) -> httpx.Response:
        return await self.app.client.post(
            f"{outlet_inv(self.a)}/transfers",
            headers={**(who or self.b.buyer).headers, "Idempotency-Key": idem or tkey()},
            json={"to_outlet_id": to or self.other, "lines": [{"item_id": i, "qty": q} for i, q in lines]},
        )

    async def sent(self, *lines: tuple[str, int]) -> dict[str, Any]:
        resp = await self.send(*lines)
        assert resp.status_code == 201, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def receive(self, t: dict[str, Any], *short: tuple[str, int], expect: int = 200, **kw: Any) -> Any:
        body = {"version": t["version"], "lines": [{"item_id": i, "qty_received": q} for i, q in short], **kw}
        url = f"{outlet_inv(self.other)}/transfers/{t['id']}/receive"
        return await call(self.app, "POST", url, self.b_manager.headers, expect, **body)

    async def cancel(self, t: dict[str, Any], *, expect: int = 200, **kw: Any) -> Any:
        body = {"version": t["version"], "reason": "not needed any more", **kw}
        url = f"{outlet_inv(self.a)}/transfers/{t['id']}/cancel"
        return await call(self.app, "POST", url, self.b.buyer.headers, expect, **body)


async def moves(app: DbApp) -> Moves:
    b = await buying(app)
    return Moves(
        b,
        a_kitchen=await staff(app, "KITCHEN_MANAGER", b.outlet),
        b_manager=await staff(app, "INVENTORY_MANAGER", b.shop.other_outlet),
    )


async def conserved(app: DbApp, transfer_id: str) -> dict[str, int]:
    """Value out of the source = value into the destination + the transit loss (asserted; returned)."""
    tid = uuid.UUID(transfer_id)
    t = (
        await db_rows(
            app.db, "SELECT status, value_paise, received_value_paise FROM stock_transfers WHERE id = $1", tid
        )
    )[0]
    portions = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(p.cost_paise), 0) AS cost, coalesce(sum(p.qty), 0) AS qty"
            " FROM stock_transfer_portions p JOIN stock_transfer_lines l ON l.id = p.line_id WHERE l.transfer_id = $1",
            tid,
        )
    )[0]
    arrived = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(b.cost_paise), 0) AS cost, coalesce(sum(b.qty_received), 0) AS qty"
            " FROM inventory_batches b JOIN stock_transfer_portions p ON p.dest_batch_id = b.id"
            " JOIN stock_transfer_lines l ON l.id = p.line_id WHERE l.transfer_id = $1",
            tid,
        )
    )[0]
    lost = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(value_paise), 0) AS value, coalesce(sum(qty), 0) AS qty FROM wastage_entries"
            " WHERE transfer_id = $1",
            tid,
        )
    )[0]
    assert t["value_paise"] == portions["cost"], (dict(t), dict(portions))
    if t["status"] == "RECEIVED":
        assert t["received_value_paise"] == arrived["cost"]
        assert portions["cost"] == arrived["cost"] + lost["value"], (dict(portions), dict(arrived), dict(lost))
        assert portions["qty"] == arrived["qty"] + lost["qty"]
    else:
        assert arrived["qty"] == 0 and lost["qty"] == 0
    return {
        "sent": int(portions["cost"]),
        "arrived": int(arrived["cost"]),
        "lost": int(lost["value"]),
        "lost_qty": int(lost["qty"]),
    }
