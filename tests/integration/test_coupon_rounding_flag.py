"""`coupon.rounding_v2` end to end: the flag is evaluated ONCE at validate time and the chosen strategy is returned;
reserve stores the RECORDED strategy and amounts and never evaluates the flag, so ramping the flag between validate
and reserve cannot change a customer's discount mid-checkout."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common.static_data.coupons import ENGINE_VERSION
from app.common.static_data.feature_flags import FlagKey
from app.core.uow import UnitOfWork
from app.modules.coupons.redemption import CouponRedemptionService, ReserveRequest
from app.modules.flags.service import FlagService
from tests.conftest import DbApp, make_settings
from tests.integration.auth_helpers import db_fetch
from tests.integration.coupon_support import CUSTOMER, _category, _product, create_coupon, customer, shop

pytestmark = pytest.mark.db
FLAGS = "/api/v1/admin/feature-flags"
KEY = FlagKey.COUPON_ROUNDING_V2.value


async def _ramp(app: DbApp, h: dict[str, str], version: int, bps: int) -> int:
    resp = await app.client.patch(
        f"{FLAGS}/{KEY}", headers=h, json={"version": version, "reason": f"ramp to {bps} bps", "rollout_bps": bps}
    )
    assert resp.status_code == 200, resp.text
    new_version: int = resp.json()["data"]["version"]
    return new_version


async def test_ramping_the_flag_between_validate_and_reserve_does_not_change_the_amount(
    db_app: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await shop(db_app)
    odd = await _category(db_app, s.root, "Sides")
    (variant,) = await _product(db_app, s.root, odd, "Raita", [("RAITA", 1001)])  # 50 % = 500.5 paise
    h, customer_id = await customer(db_app)
    coupon = await create_coupon(db_app, s.root, code="HALFOFF50", percent_bps=5000)
    created = await db_app.client.post(FLAGS, headers=s.root, json={"key": KEY, "reason": "introduce the flag"})
    assert created.status_code == 201
    enabled = await db_app.client.patch(
        f"{FLAGS}/{KEY}", headers=s.root, json={"version": 1, "reason": "enable at 0 %", "enabled": True}
    )
    version: int = enabled.json()["data"]["version"]
    body = {"outlet_id": s.outlet, "items": [{"variant_id": variant, "qty": 1}], "codes": ["HALFOFF50"]}

    # 1. validate at 0 %: half_up -> 501
    validated: dict[str, Any] = (await db_app.client.post(f"{CUSTOMER}/coupons/validate", headers=h, json=body)).json()[
        "data"
    ]
    assert (validated["rounding_strategy"], validated["item_discount_paise"]) == ("half_up", 501)

    # 2. the flag is ramped to 100 % while this customer is paying
    version = await _ramp(db_app, s.root, version, 10_000)

    # 3. reserve uses what validate RECORDED; it must never evaluate the flag (it would now say half_even)
    def no_flags(*_: Any, **__: Any) -> Any:
        raise AssertionError("reserve evaluated a feature flag")

    monkeypatch.setattr(FlagService, "evaluate", no_flags)
    monkeypatch.setattr(FlagService, "is_on", no_flags)
    engine = create_async_engine(db_app.db.app_url)
    try:
        async with UnitOfWork(async_sessionmaker(engine, expire_on_commit=False)) as uow:
            applied = validated["applied"][0]
            redemption = await CouponRedemptionService(uow, make_settings()).reserve(
                ReserveRequest(
                    coupon_id=uuid.UUID(coupon["id"]),
                    customer_id=customer_id,
                    order_ref="ORD-RAMP-1",
                    idempotency_key="ramp-1",
                    item_discount_paise=applied["item_discount_paise"],
                    delivery_discount_paise=applied["delivery_discount_paise"],
                    engine_version=validated["engine_version"],
                    rounding_strategy=validated["rounding_strategy"],
                )
            )
            await uow.commit()
    finally:
        await engine.dispose()
    monkeypatch.undo()
    stored = await db_fetch(
        db_app.db,
        "SELECT amount_paise, rounding_strategy, engine_version FROM coupon_redemptions WHERE id = $1",
        redemption.id,
    )
    assert (stored[0]["amount_paise"], stored[0]["rounding_strategy"], stored[0]["engine_version"]) == (
        501,
        "half_up",
        ENGINE_VERSION,
    )

    # 4. a NEW cart validated after the ramp gets the new strategy (one evaluation per cart)
    fresh = (await db_app.client.post(f"{CUSTOMER}/coupons/validate", headers=h, json=body)).json()["data"]
    assert (fresh["rounding_strategy"], fresh["item_discount_paise"]) == ("half_even", 500)


async def test_validate_evaluates_the_flag_exactly_once_per_cart(
    db_app: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app)
    await create_coupon(db_app, s.root, code="STACKA01", percent_bps=1000, stackable=True)
    await create_coupon(db_app, s.root, code="STACKB01", percent_bps=500, stackable=True)
    calls: list[str] = []
    original = FlagService.evaluate

    def counting(self: FlagService, key: Any, ctx: Any) -> Any:
        calls.append(str(key))
        return original(self, key, ctx)

    monkeypatch.setattr(FlagService, "evaluate", counting)
    body = {
        "outlet_id": s.outlet,
        "items": [{"variant_id": s.biryani_large, "qty": 2}, {"variant_id": s.cola, "qty": 3}],
        "codes": ["STACKA01", "STACKB01"],
    }
    resp = await db_app.client.post(f"{CUSTOMER}/coupons/validate", headers=h, json=body)
    assert resp.status_code == 200 and len(resp.json()["data"]["applied"]) == 2
    assert calls == [KEY]  # two coupons, two lines: ONE evaluation for the cart
