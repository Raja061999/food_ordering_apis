"""
PURPOSE:    Shared setup for checkout tests: an orderable shop (zone + all-week windows), a customer with an address
            and a cart, the pricing hash they were shown, and POST /checkout with an Idempotency-Key.
LAYER:      tests
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from tests.conftest import DbApp
from tests.integration.cart_support import ADDRESSES, CART, address_body, item
from tests.integration.coupon_support import CUSTOMER, Shop, customer
from tests.integration.test_cart_pricing import priced_shop

CHECKOUT = f"{CUSTOMER}/checkout"
ORDERS = f"{CUSTOMER}/orders"


@dataclass(frozen=True, slots=True)
class Buyer:
    headers: dict[str, str]
    customer_id: Any
    address_id: str


async def ready_shop(app: DbApp, *, min_order: int = 0) -> Shop:
    return await priced_shop(app, min_order=min_order)


async def buyer(app: DbApp, s: Shop, phone: str, *lines: tuple[str, int], address: bool = True) -> Buyer:
    h, cid = await customer(app, phone=phone)
    address_id = ""
    if address:
        resp = await app.client.post(ADDRESSES, headers=h, json=address_body())
        assert resp.status_code == 201, resp.text
        address_id = str(resp.json()["data"]["id"])
    for variant, qty in lines:
        added = await app.client.post(f"{CART}/items", headers=h, json=item(s.outlet, variant, qty))
        assert added.status_code == 200, added.text
    return Buyer(h, cid, address_id)


async def shown_hash(app: DbApp, b: Buyer) -> str:
    resp = await app.client.get(CART, headers=b.headers)
    assert resp.status_code == 200, resp.text
    pricing = resp.json()["data"]["pricing"]
    return str(pricing["pricing_hash"]) if pricing else "0" * 64


async def checkout(
    app: DbApp, b: Buyer, key: str, *, pricing_hash: str | None = None, method: str = "COD", **extra: Any
) -> httpx.Response:
    body: dict[str, Any] = {
        "payment_method": method,
        "pricing_hash": pricing_hash if pricing_hash is not None else await shown_hash(app, b),
        **extra,
    }
    return await app.client.post(CHECKOUT, headers={**b.headers, "Idempotency-Key": key}, json=body)
