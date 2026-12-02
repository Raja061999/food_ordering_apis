"""
PURPOSE:    Shared setup for the 5a-1 tests (profile, addresses, cart): delivery zones, address payloads, guest headers,
            direct-SQL helpers. Builds on coupon_support.shop() (published catalog on two outlets).
LAYER:      tests
"""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg

from tests.conftest import DbApp, ScratchDb
from tests.integration.coupon_support import ADMIN, CUSTOMER, Shop

CART = f"{CUSTOMER}/cart"
GUEST = f"{CUSTOMER}/guest-cart"
PROFILE = f"{CUSTOMER}/profile"
ADDRESSES = f"{CUSTOMER}/addresses"
GUEST_HEADER = "X-Guest-Cart"

# Koramangala-ish box around the default seed_outlet location (12.9719, 77.6412)
CORE_RING = [[77.60, 12.94], [77.68, 12.94], [77.68, 13.00], [77.60, 13.00], [77.60, 12.94]]
INSIDE = (12.9719, 77.6412)
OUTSIDE = (13.20, 77.90)


async def add_zone(app: DbApp, shop: Shop, outlet: str | None = None, *, fee: int = 4000, min_order: int = 0) -> str:
    resp = await app.client.post(
        f"{ADMIN}/outlets/{outlet or shop.outlet}/zones",
        headers=shop.root,
        json={
            "name": "Core",
            "area": {"type": "Polygon", "coordinates": [CORE_RING]},
            "fee_paise": fee,
            "min_order_paise": min_order,
            "eta_minutes": 30,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["data"]["id"])


def address_body(
    label: str = "Home", *, at: tuple[float, float] = INSIDE, state: str = "29", **extra: Any
) -> dict[str, Any]:
    return {
        "label": label,
        "line1": "Flat 4B, Lotus Residency",
        "line2": "17th Main",
        "landmark": "Opp. BDA complex",
        "city": "Bengaluru",
        "pincode": "560034",
        "state_code": state,
        "lat": at[0],
        "lng": at[1],
        **extra,
    }


def guest(token: str) -> dict[str, str]:
    return {GUEST_HEADER: token}


async def new_guest_cart(app: DbApp) -> str:
    resp = await app.client.post(GUEST)
    assert resp.status_code == 201, resp.text
    token: str = resp.json()["data"]["guest_token"]
    return token


def item(outlet: str, variant: str, qty: int = 1, **extra: Any) -> dict[str, Any]:
    return {"outlet_id": outlet, "variant_id": variant, "qty": qty, **extra}


async def db_rows(db: ScratchDb, statement: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        return list(await conn.fetch(statement, *args))
    finally:
        await conn.close()


async def db_val(db: ScratchDb, statement: str, *args: Any) -> Any:
    rows = await db_rows(db, statement, *args)
    return rows[0][0] if rows else None


def uid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
