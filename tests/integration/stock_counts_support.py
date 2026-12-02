"""
PURPOSE:    Shared setup for the Phase 8c-1 stock count tests: the 8b-2 shop (outlet A with its buyer = an inventory
            manager, the outlet manager, the kitchen manager, costed batches through a real GRN) plus a SECOND
            inventory manager at A (four eyes), and the count calls (open, record, submit, post, cancel, read).
LAYER:      tests
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tests.conftest import DbApp
from tests.integration.inventory_support import call, outlet_inv
from tests.integration.kitchen_support import Staff, staff
from tests.integration.stock_moves_support import Moves, moves


@dataclass
class Counting:
    m: Moves  # the 8b-2 setup: m.b.buyer = INVENTORY_MANAGER at A, m.b.approver = OUTLET_MANAGER (read only)
    second: Staff  # another INVENTORY_MANAGER at A: the second pair of eyes

    @property
    def app(self) -> DbApp:
        return self.m.app

    @property
    def a(self) -> str:
        return self.m.a

    @property
    def buyer(self) -> Staff:
        return self.m.b.buyer

    def url(self, path: str = "") -> str:
        return f"{outlet_inv(self.a)}/counts{path}"

    async def open(self, *item_ids: str, who: Staff | None = None, expect: int = 201, **kw: Any) -> Any:
        body: dict[str, Any] = {"item_ids": list(item_ids)} if item_ids else {}
        return await call(self.app, "POST", self.url(), (who or self.buyer).headers, expect, **body, **kw)

    async def record(
        self, c: dict[str, Any], *lines: tuple[str, int], who: Staff | None = None, expect: int = 200
    ) -> Any:
        body = [{"item_id": i, "counted_qty": q} for i, q in lines]
        return await call(
            self.app, "PUT", self.url(f"/{c['id']}/lines"), (who or self.buyer).headers, expect, lines=body
        )

    async def step(
        self, c: dict[str, Any], action: str, *, who: Staff | dict[str, str] | None = None, expect: int = 200, **kw: Any
    ) -> Any:
        headers = who if isinstance(who, dict) else (who or self.buyer).headers
        body = {"version": c["version"], **kw}
        return await call(self.app, "POST", self.url(f"/{c['id']}/{action}"), headers, expect, **body)

    async def get(self, c: dict[str, Any], who: Staff | None = None) -> Any:
        return await call(self.app, "GET", self.url(f"/{c['id']}"), (who or self.buyer).headers)


async def counting(app: DbApp) -> Counting:
    m = await moves(app)
    return Counting(m, second=await staff(app, "INVENTORY_MANAGER", m.a))


def lines_of(c: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {ln["item_id"]: ln for ln in c["lines"]}
