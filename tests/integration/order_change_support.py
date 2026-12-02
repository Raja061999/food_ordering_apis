"""
PURPOSE:    Shared setup for the 5c order modify / cancel tests: a placed COD or paid ONLINE order (through the real
            checkout + payment path), and preview / modify / cancel calls with the body shapes of the API.
LAYER:      tests
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from app.messaging.base_consumer import Outcome
from tests.conftest import DbApp
from tests.integration.cart_support import CART, db_val
from tests.integration.checkout_support import CHECKOUT, ORDERS, Buyer, buyer, checkout, ready_shop
from tests.integration.coupon_support import Shop, insert_coupon
from tests.integration.payment_support import deliver, pay, payments_consumer, ref_of

_keys = itertools.count(1)


def key(prefix: str = "key") -> str:
    """A fresh Idempotency-Key (8-80 chars)."""
    return f"{prefix}-{next(_keys):08d}"


@dataclass
class Placed:
    shop: Shop
    buyer: Buyer
    order_id: str
    detail: dict[str, Any]

    @property
    def version(self) -> int:
        return int(self.detail["version"])

    @property
    def address_id(self) -> str:
        return self.buyer.address_id


async def place(
    app: DbApp,
    phone: str,
    *lines: tuple[str, int],
    shop: Shop | None = None,
    coupon: str | None = None,
    coupon_fields: dict[str, Any] | None = None,
    method: str = "COD",
) -> Placed:
    """A real order: shop (unless given) -> buyer + cart [+ coupon] -> checkout (ONLINE: pay + consume)."""
    s = shop or await ready_shop(app)
    b = await buyer(app, s, phone, *lines)
    if coupon:
        if not await db_val(app.db, "SELECT count(*) FROM coupons WHERE code = $1", coupon):
            await insert_coupon(app.db, coupon, **(coupon_fields or {}))
        applied = await app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": coupon})
        assert applied.json()["data"]["applied"], applied.text
    resp = await checkout(app, b, key("checkout"), method=method)
    if method == "ONLINE":
        assert resp.status_code == 202, resp.text
        await pay(app, ref_of(resp.json()))
        async with payments_consumer(app) as consumer:
            assert await deliver(consumer) == [Outcome.PROCESSED]
        saga = resp.json()["data"]["saga_id"]
        order_id = (await app.client.get(f"{CHECKOUT}/{saga}", headers=b.headers)).json()["data"]["order_id"]
    else:
        assert resp.status_code == 201, resp.text
        order_id = resp.json()["data"]["order"]["id"]
    return Placed(s, b, str(order_id), await detail(app, b, str(order_id)))


async def detail(app: DbApp, b: Buyer, order_id: str) -> dict[str, Any]:
    resp = await app.client.get(f"{ORDERS}/{order_id}", headers=b.headers)
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


def body(lines: list[tuple[str, int]], address_id: str, version: int, **extra: Any) -> dict[str, Any]:
    return {
        "lines": [{"variant_id": v, "qty": q} for v, q in lines],
        "address_id": address_id,
        "expected_order_version": version,
        **extra,
    }


async def preview(app: DbApp, p: Placed, lines: list[tuple[str, int]], **extra: Any) -> httpx.Response:
    address = extra.pop("address_id", p.address_id)
    version = extra.pop("version", p.version)
    return await app.client.post(
        f"{ORDERS}/{p.order_id}/modify-preview", headers=p.buyer.headers, json=body(lines, address, version, **extra)
    )


async def modify(
    app: DbApp,
    p: Placed,
    lines: list[tuple[str, int]],
    *,
    idem: str | None = None,
    pricing_hash: str | None = None,
    **extra: Any,
) -> httpx.Response:
    """POST modify. Without `pricing_hash`, previews the same body first and sends its hash (the client flow)."""
    if pricing_hash is None:
        shown = await preview(app, p, lines, **dict(extra))
        assert shown.status_code == 200, shown.text
        pricing_hash = shown.json()["data"]["pricing_hash"]
    address = extra.pop("address_id", p.address_id)
    version = extra.pop("version", p.version)
    payload = body(lines, address, version, expected_pricing_hash=pricing_hash, **extra)
    return await app.client.post(
        f"{ORDERS}/{p.order_id}/modify",
        headers={**p.buyer.headers, "Idempotency-Key": idem or key("modify")},
        json=payload,
    )


async def cancel(
    app: DbApp, p: Placed, *, idem: str | None = None, reason: str = "CUSTOMER_CHANGED_MIND"
) -> httpx.Response:
    return await app.client.post(
        f"{ORDERS}/{p.order_id}/cancel",
        headers={**p.buyer.headers, "Idempotency-Key": idem or key("cancel")},
        json={"reason": reason},
    )


def as_uuid(value: Any) -> uuid.UUID:
    return uuid.UUID(str(value))
