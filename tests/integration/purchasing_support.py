"""
PURPOSE:    Shared setup for the Phase 8b-1 purchasing tests: a shop with an inventory manager (raises orders) and an
            outlet manager (approves them), suppliers and their items, purchase orders through their lifecycle, goods
            receipts with an Idempotency-Key, and the valuation check (batch costs add up to what was received).
LAYER:      tests
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx

from tests.conftest import DbApp
from tests.integration.cart_support import db_rows
from tests.integration.checkout_support import ready_shop
from tests.integration.coupon_support import ADMIN, Shop
from tests.integration.inventory_support import INV, call, item
from tests.integration.kitchen_support import Staff, staff

SUPPLIERS = f"{INV}/suppliers"
_codes = itertools.count(1)
_keys = itertools.count(1)


def pos(outlet: str, path: str = "") -> str:
    return f"{ADMIN}/outlets/{outlet}/purchase-orders{path}"


def soon(days: int = 10) -> date:
    return date.today() + timedelta(days=days)


def key() -> str:
    return f"grn-key-{next(_keys):06d}"


@dataclass
class Buying:
    app: DbApp
    shop: Shop
    buyer: Staff  # INVENTORY_MANAGER of the outlet (purchase:manage, no purchase:approve)
    approver: Staff  # OUTLET_MANAGER of the outlet (purchase:approve)
    supplier: str
    chicken: str  # FEFO, grams
    rice: str  # FIFO, grams

    @property
    def root(self) -> dict[str, str]:
        return self.shop.root

    @property
    def outlet(self) -> str:
        return self.shop.outlet

    async def draft(self, *lines: tuple[str, int, int, int], who: Staff | None = None, expect: int = 201) -> Any:
        """lines: (item, packs, pack_size, price_per_pack_paise)."""
        body = {
            "supplier_id": self.supplier,
            "lines": [{"item_id": i, "packs": n, "pack_size": s, "price_per_pack_paise": p} for i, n, s, p in lines],
        }
        return await call(self.app, "POST", pos(self.outlet), (who or self.buyer).headers, expect, **body)

    async def act(self, po: dict[str, Any], action: str, who: Staff, expect: int = 200, **body: Any) -> Any:
        body.setdefault("version", po["version"])
        return await call(self.app, "POST", pos(self.outlet, f"/{po['id']}/{action}"), who.headers, expect, **body)

    async def approved(self, *lines: tuple[str, int, int, int]) -> dict[str, Any]:
        po = await self.draft(*lines)
        po = await self.act(po, "submit", self.buyer)
        approved: dict[str, Any] = await self.act(po, "approve", self.approver)
        return approved

    async def get(self, po_id: str) -> dict[str, Any]:
        data: dict[str, Any] = await call(self.app, "GET", pos(self.outlet, f"/{po_id}"), self.buyer.headers)
        return data

    async def receive(self, po: dict[str, Any], *lines: dict[str, Any], **kw: Any) -> httpx.Response:
        return await receive(self.app, self.buyer.headers, self.outlet, po["id"], list(lines), **kw)


def line(po: dict[str, Any], item_id: str, packs: int, **extra: Any) -> dict[str, Any]:
    """A receipt line for the order's line of `item_id`."""
    po_line = next(ln for ln in po["lines"] if ln["item_id"] == item_id)
    return {"po_line_id": po_line["id"], "packs": packs, **extra}


async def receive(
    app: DbApp,
    headers: dict[str, str],
    outlet: str,
    po_id: str,
    lines: list[dict[str, Any]],
    *,
    idem: str | None = None,
    **body: Any,
) -> httpx.Response:
    return await app.client.post(
        pos(outlet, f"/{po_id}/receipts"),
        headers={**headers, "Idempotency-Key": idem or key()},
        json={"lines": lines, **body},
    )


async def supplier(app: DbApp, root: dict[str, str], code: str | None = None, **fields: Any) -> str:
    code = code or f"SUP-{next(_codes):04d}"
    data = await call(app, "POST", SUPPLIERS, root, 201, code=code, name=f"Supplier {code}", **fields)
    return str(data["id"])


async def supplies(
    app: DbApp,
    root: dict[str, str],
    supplier_id: str,
    item_id: str,
    pack_size: int,
    *,
    price: int | None = None,
    preferred: bool = False,
    expect: int = 200,
) -> Any:
    return await call(
        app,
        "PUT",
        f"{SUPPLIERS}/{supplier_id}/items/{item_id}",
        root,
        expect,
        pack_size=pack_size,
        last_price_paise=price,
        is_preferred=preferred,
    )


async def buying(app: DbApp) -> Buying:
    shop = await ready_shop(app)
    root = shop.root
    return Buying(
        app,
        shop,
        buyer=await staff(app, "INVENTORY_MANAGER", shop.outlet),
        approver=await staff(app, "OUTLET_MANAGER", shop.outlet),
        supplier=await supplier(app, root),
        chicken=await item(app, root, f"CHICKEN-{next(_codes)}", rule="FEFO"),
        rice=await item(app, root, f"RICE-{next(_codes)}", rule="FIFO"),
    )


async def valued(app: DbApp, outlet: str, item_id: str) -> dict[str, int]:
    """GRN batches vs the receipt lines vs the GRN ledger rows: they must agree (asserted here, returned)."""
    oid, iid = uuid.UUID(outlet), uuid.UUID(item_id)
    batches = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(cost_paise), 0) AS cost, coalesce(sum(qty_received), 0) AS qty, count(*) AS n"
            " FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2 AND source = 'GRN'",
            oid,
            iid,
        )
    )[0]
    lines = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(l.cost_paise), 0) AS cost, coalesce(sum(l.qty), 0) AS qty, count(*) AS n"
            " FROM goods_receipt_lines l JOIN goods_receipts r ON r.id = l.receipt_id"
            " WHERE r.outlet_id = $1 AND l.item_id = $2",
            oid,
            iid,
        )
    )[0]
    ledger = (
        await db_rows(
            app.db,
            "SELECT coalesce(sum(on_hand_delta), 0) AS qty, count(*) AS n FROM stock_ledger"
            " WHERE outlet_id = $1 AND item_id = $2 AND kind = 'GRN'",
            oid,
            iid,
        )
    )[0]
    assert (batches["cost"], batches["qty"], batches["n"]) == (lines["cost"], lines["qty"], lines["n"])
    assert (ledger["qty"], ledger["n"]) == (lines["qty"], lines["n"])  # one GRN ledger row per batch
    return {"cost": int(batches["cost"]), "qty": int(batches["qty"]), "batches": int(batches["n"])}
