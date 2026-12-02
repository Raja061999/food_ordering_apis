"""
PURPOSE:    Shared setup for coupon tests: a small published catalog, customers, coupons via the admin API, and a
            session factory on the scratch DB for service-level (concurrency) tests.
LAYER:      tests
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from app.common.ids import uuid7
from tests.conftest import DbApp, ScratchDb
from tests.integration.auth_helpers import bearer, login_admin, register_customer, seed_admin, seed_outlet

ADMIN = "/api/v1/admin"
CUSTOMER = "/api/v1/customer"
CAT = f"{ADMIN}/catalog"


@dataclass(frozen=True, slots=True)
class Shop:
    root: dict[str, str]  # SUPER_ADMIN headers
    outlet: str
    other_outlet: str
    biryani_cat: str
    mains_cat: str
    drinks_cat: str
    biryani_small: str  # 19900
    biryani_large: str  # 34900
    cola: str  # 5000


async def _category(app: DbApp, h: dict[str, str], name: str, parent: str | None = None) -> str:
    resp = await app.client.post(f"{CAT}/categories", headers=h, json={"name": name, "parent_id": parent})
    assert resp.status_code == 201, resp.text

    def find(tree: list[dict[str, Any]]) -> str:
        for node in tree:
            if node["name"] == name:
                return str(node["id"])
            if node["children"] and (hit := find(node["children"])):
                return hit
        return ""

    return find(resp.json()["data"])


async def _product(
    app: DbApp, h: dict[str, str], category: str, name: str, variants: list[tuple[str, int]]
) -> list[str]:
    resp = await app.client.post(
        f"{CAT}/products",
        headers=h,
        json={
            "category_id": category,
            "name": name,
            "is_veg": False,
            "kind": "SIMPLE",
            "hsn_code": "9963",
            "tax_class": "RESTAURANT_SERVICE",
            "variants": [
                {"sku": sku, "label": sku, "price_paise": price, "mrp_paise": price + 1000, "cost_paise": price // 2}
                for sku, price in variants
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    product = resp.json()["data"]
    pub = await app.client.post(f"{CAT}/products/{product['id']}/publish", headers=h)
    assert pub.status_code == 200, pub.text
    by_sku = {v["sku"]: str(v["id"]) for v in pub.json()["data"]["variants"]}
    return [by_sku[sku] for sku, _ in variants]


async def shop(app: DbApp) -> Shop:
    await seed_admin(app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(app.client, email="root@example.com"))["access_token"])
    outlet = str(await seed_outlet(app.db))
    other = str(await seed_outlet(app.db))
    mains = await _category(app, root, "Mains")
    biryani_cat = await _category(app, root, "Biryani", mains)
    drinks = await _category(app, root, "Drinks")
    small, large = await _product(app, root, biryani_cat, "Chicken Biryani", [("BIR-S", 19900), ("BIR-L", 34900)])
    (cola,) = await _product(app, root, drinks, "Cola", [("COLA", 5000)])
    return Shop(root, outlet, other, biryani_cat, mains, drinks, small, large, cola)


async def customer(app: DbApp, phone: str = "+919876543201") -> tuple[dict[str, str], uuid.UUID]:
    tokens = await register_customer(app.client, phone=phone)
    conn = await asyncpg.connect(app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        customer_id = await conn.fetchval("SELECT id FROM customers WHERE phone = $1", phone)
    finally:
        await conn.close()
    return bearer(tokens["access_token"]), customer_id


async def insert_customers(db: ScratchDb, n: int) -> list[uuid.UUID]:
    ids = [uuid7() for _ in range(n)]
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.executemany(
            "INSERT INTO customers (id, phone, name, status) VALUES ($1, $2, 'Buyer', 'ACTIVE')",
            [(cid, f"+918{cid.int % 10**9:09d}") for cid in ids],  # unique across calls (uuid7 random bits)
        )
    finally:
        await conn.close()
    return ids


def window(days_before: int = 1, days_after: int = 30) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "valid_from": (now - timedelta(days=days_before)).isoformat(),
        "valid_to": (now + timedelta(days=days_after)).isoformat(),
    }


async def create_coupon(
    app: DbApp, h: dict[str, str], *, activate: bool = True, expect: int = 201, **body: Any
) -> dict[str, Any]:
    payload = {"name": "Test coupon", "type": "PERCENT", "percent_bps": 1000, **window(), **body}
    resp = await app.client.post(f"{ADMIN}/coupons", headers=h, json=payload)
    assert resp.status_code == expect, resp.text
    coupon: dict[str, Any] = resp.json()["data"]
    if activate and expect == 201:
        act = await app.client.post(
            f"{ADMIN}/coupons/{coupon['id']}/activate", headers=h, json={"version": coupon["version"]}
        )
        assert act.status_code == 200, act.text
        coupon = act.json()["data"]
    return coupon


async def sql(db: ScratchDb, statement: str, *args: Any) -> str:
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        result: str = await conn.execute(statement, *args)
        return result
    finally:
        await conn.close()


async def insert_coupon(db: ScratchDb, code: str, **fields: Any) -> uuid.UUID:
    """An ACTIVE 10 % coupon valid now (DB clock), inserted directly; `fields` override columns."""
    values: dict[str, Any] = {
        "id": uuid7(),
        "code": code,
        "name": code,
        "description": "",
        "type": "PERCENT",
        "percent_bps": 1000,
        "min_order_paise": 0,
        "total_usage_limit": None,
        "per_user_limit": None,
        "stackable": False,
        "priority": 0,
        "status": "ACTIVE",
        "targeted": False,
        "first_order_only": False,
        **fields,
    }
    columns = ", ".join(values)
    params = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    await sql(
        db,
        f"INSERT INTO coupons ({columns}, valid_from, valid_to) "  # noqa: S608 - test helper, fixed column names
        f"VALUES ({params}, now() - interval '1 day', now() + interval '30 days')",
        *values.values(),
    )
    coupon_id: uuid.UUID = values["id"]
    return coupon_id
