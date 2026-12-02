"""Delivery addresses on a real Postgres: CRUD, the first address is the default, one default per customer under
concurrency (20 concurrent set-default -> exactly one), the cap under concurrency (20 inserts at count 9 -> exactly
one), deleting the default promotes the newest remaining address, IDOR (another customer's id -> 404 everywhere),
GST state validation, serviceability inside / outside a zone, Cache-Control: no-store."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.uow import UnitOfWork
from app.modules.customers.address_service import AddressLimitReachedError, AddressService
from app.modules.customers.repository import AddressRepository
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import ADDRESSES, INSIDE, OUTSIDE, add_zone, address_body, db_val
from tests.integration.coupon_support import customer, shop

pytestmark = pytest.mark.db


async def _create(app: DbApp, h: dict[str, str], **kw: object) -> dict[str, object]:
    resp = await app.client.post(ADDRESSES, headers=h, json=address_body(**kw))  # type: ignore[arg-type]
    assert resp.status_code == 201, resp.text
    data: dict[str, object] = resp.json()["data"]
    return data


async def test_crud_first_is_default_and_default_moves(db_app: DbApp) -> None:
    h, _ = await customer(db_app)
    home = await _create(db_app, h, label="Home")
    assert home["is_default"] is True  # the first address is the default
    office = await _create(db_app, h, label="Office", is_default=True)
    listed = (await db_app.client.get(ADDRESSES, headers=h)).json()["data"]
    assert [(a["label"], a["is_default"]) for a in listed] == [("Office", True), ("Home", False)]
    patched = await db_app.client.patch(
        f"{ADDRESSES}/{home['id']}", headers=h, json={"label": "Home 2", "lat": 12.95, "lng": 77.62}
    )
    assert patched.status_code == 200 and patched.json()["data"]["label"] == "Home 2"
    assert patched.json()["data"]["lat"] == pytest.approx(12.95)
    moved = await db_app.client.post(f"{ADDRESSES}/{home['id']}/default", headers=h)
    assert moved.status_code == 200 and moved.json()["data"]["is_default"] is True
    assert (await db_app.client.get(f"{ADDRESSES}/{office['id']}", headers=h)).json()["data"]["is_default"] is False


async def test_validation_and_mass_assignment(db_app: DbApp) -> None:
    h, _ = await customer(db_app)
    for bad in ({"state_code": "25"}, {"state_code": "99"}, {"pincode": "012345"}, {"lat": 95.0}):
        resp = await db_app.client.post(ADDRESSES, headers=h, json={**address_body(), **bad})
        assert resp.status_code == 422, bad
    home = await _create(db_app, h)
    sneaky = await db_app.client.patch(f"{ADDRESSES}/{home['id']}", headers=h, json={"is_default": False})
    assert sneaky.status_code == 422  # is_default is not a PATCH field (unknown fields are rejected)
    half = await db_app.client.patch(f"{ADDRESSES}/{home['id']}", headers=h, json={"lat": 12.9})
    assert half.status_code == 422  # lat without lng


async def test_cap_of_ten(db_app: DbApp) -> None:
    h, _ = await customer(db_app)
    for i in range(10):
        await _create(db_app, h, label=f"A{i}")
    resp = await db_app.client.post(ADDRESSES, headers=h, json=address_body(label="A10"))
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "ADDRESS_LIMIT_REACHED"


async def test_deleting_the_default_promotes_the_newest_remaining(db_app: DbApp) -> None:
    h, cid = await customer(db_app)
    first = await _create(db_app, h, label="First")
    second = await _create(db_app, h, label="Second")
    await _create(db_app, h, label="Third")
    third_id = await db_val(db_app.db, "SELECT id FROM customer_addresses WHERE label = 'Third'")
    resp = await db_app.client.delete(f"{ADDRESSES}/{first['id']}", headers=h)  # First was the default
    assert resp.status_code == 200 and resp.json()["data"]["promoted_default_id"] == str(third_id)
    await db_app.client.delete(f"{ADDRESSES}/{second['id']}", headers=h)  # not the default: nothing promoted
    defaults = await db_val(
        db_app.db,
        "SELECT count(*) FROM customer_addresses WHERE customer_id = $1 AND is_default AND deleted_at IS NULL",
        cid,
    )
    assert defaults == 1
    assert (await db_app.client.get(f"{ADDRESSES}/{first['id']}", headers=h)).status_code == 404  # soft-deleted


async def test_another_customers_address_is_not_found_everywhere(db_app: DbApp) -> None:
    a, _ = await customer(db_app, phone="+919876543201")
    b, _ = await customer(db_app, phone="+919876543202")
    mine = await _create(db_app, a)
    target = f"{ADDRESSES}/{mine['id']}"
    attempts = [
        await db_app.client.get(target, headers=b),
        await db_app.client.patch(target, headers=b, json={"label": "Hacked"}),
        await db_app.client.post(f"{target}/default", headers=b),
        await db_app.client.get(f"{target}/serviceability", headers=b),
        await db_app.client.delete(target, headers=b),
    ]
    assert [r.status_code for r in attempts] == [404] * 5  # 404, never 403: no oracle for which ids exist
    assert (await db_app.client.get(ADDRESSES, headers=b)).json()["data"] == []
    still = await db_app.client.get(target, headers=a)
    assert still.status_code == 200 and still.json()["data"]["label"] == "Home"


async def test_serviceability_inside_and_outside_a_zone(db_app: DbApp) -> None:
    s = await shop(db_app)
    await add_zone(db_app, s, fee=4000)
    h, _ = await customer(db_app)
    inside = await _create(db_app, h, label="In", at=INSIDE)
    outside = await _create(db_app, h, label="Out", at=OUTSIDE)
    got_in = (await db_app.client.get(f"{ADDRESSES}/{inside['id']}/serviceability", headers=h)).json()["data"]
    got_out = (await db_app.client.get(f"{ADDRESSES}/{outside['id']}/serviceability", headers=h)).json()["data"]
    assert got_in["serviceable"] is True and got_in["zones"][0]["outlet_id"] == s.outlet
    assert got_in["zones"][0]["fee_paise"] == 4000
    assert got_out == {"address_id": outside["id"], "serviceable": False, "zones": []}


async def test_responses_are_not_cacheable(db_app: DbApp) -> None:
    h, _ = await customer(db_app)
    resp = await db_app.client.get(ADDRESSES, headers=h)
    assert resp.headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------------------------------------- concurrency
async def test_twenty_concurrent_set_default_calls_leave_exactly_one_default(db_app: DbApp) -> None:
    h, cid = await customer(db_app)
    ids = [(await _create(db_app, h, label=f"A{i}"))["id"] for i in range(5)]
    calls = [db_app.client.post(f"{ADDRESSES}/{ids[i % 5]}/default", headers=h) for i in range(20)]
    statuses = Counter(r.status_code for r in await asyncio.gather(*calls))
    assert statuses == Counter({200: 20})  # no IntegrityError / 500: the customer lock serializes them
    defaults = await db_val(
        db_app.db,
        "SELECT count(*) FROM customer_addresses WHERE customer_id = $1 AND is_default AND deleted_at IS NULL",
        cid,
    )
    assert defaults == 1


async def test_twenty_concurrent_inserts_at_count_nine_exactly_one_succeeds(
    db_app: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Service level, 20 independent transactions at once (the HTTP test client staggers one token's requests)."""
    h, cid = await customer(db_app)
    for i in range(9):
        await _create(db_app, h, label=f"A{i}")
    # Widen the check-then-insert window: 50 ms between "count = 9" and the INSERT. Under the customer lock the 20
    # transactions serialize (~1 s, inside the role's 2 s lock_timeout); without it all 20 would count 9 and insert.
    original = AddressRepository.count_live

    async def slow_count(self: AddressRepository, customer_id: uuid.UUID) -> int:
        count = await original(self, customer_id)
        await asyncio.sleep(0.05)
        return count

    monkeypatch.setattr(AddressRepository, "count_live", slow_count)
    engine = create_async_engine(db_app.db.app_url, pool_size=25)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = make_settings(DATABASE_URL=db_app.db.app_url)

    async def insert(i: int) -> str:
        async with UnitOfWork(factory) as uow:
            try:
                await AddressService(uow, settings).create(cid, address_body(label=f"Race{i}"))
            except AddressLimitReachedError:
                return "limit"
        return "created"

    try:
        outcomes = Counter(await asyncio.gather(*(insert(i) for i in range(20))))
    finally:
        await engine.dispose()
    assert outcomes == Counter({"created": 1, "limit": 19})
    live = await db_val(
        db_app.db, "SELECT count(*) FROM customer_addresses WHERE customer_id = $1 AND deleted_at IS NULL", cid
    )
    assert live == 10
