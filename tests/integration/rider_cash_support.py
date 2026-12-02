"""
Helpers for the rider COD cash tests (Phase 9c-1): a fleet with a cashier and an outlet manager, a COD delivery
driven from the queue to DELIVERED (the customer's code), the cashier's POS shift, deposits (with an Idempotency-Key)
and reversals, and THE invariant every concurrency test ends with: each rider's stored balances equal the ledger's
sums, nothing is negative, and every deposit has exactly its drawer movement.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from tests.conftest import DbApp
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER, Fleet, Rider, fleet
from tests.integration.kitchen_support import Staff, staff
from tests.integration.order_change_support import Placed

_keys = itertools.count(1)


def new_key() -> str:
    return f"dep-{uuid.uuid4().hex[:12]}-{next(_keys)}"


@dataclass
class CashFleet:
    f: Fleet
    cashier: Staff
    cashier2: Staff
    manager: Staff  # OUTLET_MANAGER: rider_cash:reverse + dispatch:override_cash_limit

    @property
    def app(self) -> DbApp:
        return self.f.app

    def url(self, path: str) -> str:
        return self.f.url(path)

    async def open_shift(self, who: Staff, float_paise: int = 100_000) -> dict[str, Any]:
        resp = await self.app.client.post(
            self.url("/pos/shifts"), headers=who.headers, json={"opening_float_paise": float_paise}
        )
        assert resp.status_code == 201, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def delivered(self, r: Rider, *, method: str = "COD") -> tuple[Placed, dict[str, Any]]:
        """An order -> offered to `r` (the only rider near) -> accepted -> READY -> picked up -> delivered."""
        p = await self.f.order(method=method)
        await self.f.dispatch()
        d = await self.f.accept_next(r)
        await self.f.status(p.order_id, "READY")
        picked = await self.f.act(r, f"/deliveries/{d['id']}/pickup")
        assert picked.status_code == 200, picked.text
        code = await self.f.customer_code(p)
        done = await self.f.act(r, f"/deliveries/{d['id']}/deliver", code=code)
        assert done.status_code == 200, done.text
        return p, done.json()["data"]

    async def balance(self, r: Rider) -> dict[str, Any]:
        rows = await db_rows(
            self.app.db,
            "SELECT cash_in_hand_paise, shortfall_open_paise, cash_held_since, cash_hold_alerted_at, version"
            " FROM riders WHERE id = $1::uuid",
            r.id,
        )
        return dict(rows[0])

    async def deposit(
        self,
        who: Staff,
        r: Rider,
        counted: int,
        expected: int,
        mode: str = "SETTLE",
        *,
        key: str | None = None,
        reason: str | None = None,
        outlet: str | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"counted_paise": counted, "expected_balance_paise": expected, "mode": mode}
        if reason:
            body["reason_code"] = reason
        path = f"/api/v1/admin/outlets/{outlet or self.f.outlet}/riders/{r.id}/cash/deposits"
        return await self.app.client.post(path, headers={**who.headers, "Idempotency-Key": key or new_key()}, json=body)

    async def reverse(self, who: Staff, entry_id: str, reason: str = "counted into the wrong drawer") -> httpx.Response:
        return await self.app.client.post(
            self.url(f"/rider-cash/entries/{entry_id}/reverse"), headers=who.headers, json={"reason": reason}
        )

    async def my_cash(self, r: Rider) -> dict[str, Any]:
        resp = await self.app.client.get(f"{RIDER}/cash", headers=r.headers)
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data


async def cash_fleet(app: DbApp) -> CashFleet:
    f = await fleet(app)
    return CashFleet(
        f,
        await staff(app, "CASHIER", f.outlet),
        await staff(app, "CASHIER", f.outlet),
        await staff(app, "OUTLET_MANAGER", f.outlet),
    )


async def cash_invariant(app: DbApp) -> None:
    """Stored balances = the ledger's sums; >= 0; every deposit has exactly its drawer movement (same amount)."""
    rows = await db_rows(
        app.db,
        "SELECT r.id, r.cash_in_hand_paise AS cash, r.shortfall_open_paise AS short,"
        " coalesce((SELECT sum(amount_paise) FROM rider_cash_ledger l WHERE l.rider_id = r.id), 0) AS l_cash,"
        " coalesce((SELECT sum(shortfall_paise) FROM rider_cash_ledger l WHERE l.rider_id = r.id), 0) AS l_short"
        " FROM riders r",
    )
    for r in rows:
        assert r["cash"] == r["l_cash"] >= 0 and r["short"] == r["l_short"] >= 0, dict(r)
    unmatched = await db_val(
        app.db,
        "SELECT count(*) FROM rider_cash_ledger l LEFT JOIN pos_cash_movements m ON m.rider_cash_entry_id = l.id"
        " WHERE l.kind = 'DEPOSIT' AND (m.id IS NULL OR m.amount_paise <> -l.amount_paise)",
    )
    assert unmatched == 0
    held_at_zero = await db_val(
        app.db,
        "SELECT count(*) FROM rider_cash_ledger c JOIN riders r ON r.id = c.rider_id"
        " WHERE c.kind = 'COLLECTION' AND c.settlement_state = 'HELD' AND r.cash_in_hand_paise = 0",
    )
    assert held_at_zero == 0
