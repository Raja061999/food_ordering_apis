"""
The 8c-3a decisions as answered at the start of Phase 8c-3b (PROGRESS 8c-3b, ADR 0038 addendum):
  1. a closed outlet still stops checkout and OUTRANKS stock (OUTLET_CLOSED before OUT_OF_STOCK, primary
     CHECKOUT_BLOCKED); add-to-cart refuses an outlet that is not ACTIVE (404) and, as since 5a, lets a cart be built
     while the outlet is only closed by its hours or switch;
  4. the modify PREVIEW and the modify agree: the hold change is judged on the NET per-ingredient increase over every
     line (two lines sharing an ingredient: each increase fits alone, the sum does not), and a line that does not
     grow is never refused for stock;
  7. checkout's primary error: 409 OUT_OF_STOCK only when stock is the sole root cause (a MIN_ORDER it caused is
     labelled `caused_by: OUT_OF_STOCK`); with any other root cause 422 CHECKOUT_BLOCKED; `errors` always lists every
     issue in BLOCKING_PRIORITY order.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.common.static_data.pricing import BLOCKING_PRIORITY, BlockingIssue
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, db_val
from tests.integration.cart_support import item as cart_item
from tests.integration.checkout_support import Buyer, buyer, checkout, ready_shop
from tests.integration.coupon_support import Shop
from tests.integration.inventory_support import adjust, item, recipe
from tests.integration.order_change_support import Placed, detail, key, modify, place, preview

pytestmark = pytest.mark.db


@pytest.fixture
async def dapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


async def add(app: DbApp, b: Buyer, s: Shop, variant: str, qty: int) -> Any:
    return await app.client.post(f"{CART}/items", headers=b.headers, json=cart_item(s.outlet, variant, qty))


def codes(resp: Any) -> list[str]:
    return [e["code"] for e in resp.json()["errors"]]


async def issues(app: DbApp, b: Buyer) -> list[dict[str, Any]]:
    resp = await app.client.get(CART, headers=b.headers)
    assert resp.status_code == 200, resp.text
    found: list[dict[str, Any]] = resp.json()["data"]["pricing"]["blocking_issues"]
    return found


def test_the_priority_lists_every_blocking_issue_once() -> None:
    assert len(BLOCKING_PRIORITY) == len(set(BLOCKING_PRIORITY)) == len(BlockingIssue)
    assert BLOCKING_PRIORITY.index(BlockingIssue.OUT_OF_STOCK) < BLOCKING_PRIORITY.index(BlockingIssue.MIN_ORDER)


# ------------------------------------------------------------------------------------------------ decision 1
async def test_a_closed_outlet_still_stops_checkout_and_outranks_stock(dapp: DbApp) -> None:
    s = await ready_shop(dapp)
    chicken = await item(dapp, s.root, "CHICKEN")
    await recipe(dapp, s.root, s.biryani_small, (chicken, 100))
    await adjust(dapp, s.root, s.outlet, chicken, 100)
    b = await buyer(dapp, s, "+919820000001", (s.biryani_small, 1))
    await db_val(dapp.db, "UPDATE outlets SET is_open = false WHERE id = $1", uuid.UUID(s.outlet))
    # closed by the switch: the cart may still be built (5a), GET /cart and checkout say why it cannot be ordered
    assert (await add(dapp, b, s, s.cola, 1)).status_code == 200
    await adjust(dapp, s.root, s.outlet, chicken, -100)  # and out of stock as well
    assert [i["code"] for i in await issues(dapp, b)] == ["OUTLET_CLOSED", "OUT_OF_STOCK"]
    refused = await checkout(dapp, b, key("closed"))
    assert refused.status_code == 422 and codes(refused) == ["OUTLET_CLOSED", "OUT_OF_STOCK"], refused.text
    # not ACTIVE (suspended): add-to-cart refuses the outlet itself
    await db_val(dapp.db, "UPDATE outlets SET status = 'SUSPENDED' WHERE id = $1", uuid.UUID(s.outlet))
    assert (await add(dapp, b, s, s.cola, 1)).status_code == 404


# ------------------------------------------------------------------------------------------------ decision 7
async def test_stock_with_another_root_cause_is_checkout_blocked_listing_everything(dapp: DbApp) -> None:
    s = await ready_shop(dapp)
    chicken = await item(dapp, s.root, "CHICKEN")
    await recipe(dapp, s.root, s.biryani_small, (chicken, 100))
    await adjust(dapp, s.root, s.outlet, chicken, 100)
    nowhere = await buyer(dapp, s, "+919820000002", (s.biryani_small, 1), address=False)
    switched = await buyer(dapp, s, "+919820000003", (s.biryani_small, 1), (s.cola, 1))
    await adjust(dapp, s.root, s.outlet, chicken, -100)
    resp = await dapp.client.put(
        f"/api/v1/admin/outlets/{s.outlet}/overrides/{s.cola}",
        headers=s.root,
        json={"is_available": False},
    )
    assert resp.status_code in (200, 201), resp.text

    no_address = await checkout(dapp, nowhere, key("no-address"))
    assert no_address.status_code == 422 and codes(no_address) == ["NO_ADDRESS", "OUT_OF_STOCK"], no_address.text
    manual = await checkout(dapp, switched, key("manual"))
    assert manual.status_code == 422 and codes(manual) == ["UNAVAILABLE_ITEM", "OUT_OF_STOCK"], manual.text


async def test_a_real_minimum_order_is_not_blamed_on_stock(dapp: DbApp) -> None:
    s = await ready_shop(dapp, min_order=30000)
    chicken = await item(dapp, s.root, "CHICKEN")
    await recipe(dapp, s.root, s.biryani_small, (chicken, 100))
    await adjust(dapp, s.root, s.outlet, chicken, 100)
    b = await buyer(dapp, s, "+919820000004", (s.biryani_small, 1), (s.cola, 1))  # 24900: below 30000 anyway
    await adjust(dapp, s.root, s.outlet, chicken, -100)
    found = await issues(dapp, b)
    assert [i["code"] for i in found] == ["OUT_OF_STOCK", "MIN_ORDER"]
    assert "caused_by" not in found[1]["detail"]  # 19900 excluded < the 25000 shortfall: a real minimum
    refused = await checkout(dapp, b, key("real-min"))
    assert refused.status_code == 422 and codes(refused) == ["OUT_OF_STOCK", "MIN_ORDER"], refused.text


# ------------------------------------------------------------------------------------------------ decision 4
async def _agree(app: DbApp, p: Placed, lines: list[tuple[str, int]], *, apply: bool) -> bool:
    """Preview shows OUT_OF_STOCK exactly when modify answers 409 OUT_OF_STOCK. Returns 'refused'."""
    shown = await preview(app, p, lines)
    assert shown.status_code == 200, shown.text
    flagged = "OUT_OF_STOCK" in [i["code"] for i in shown.json()["data"]["blocking_issues"]]
    if not (apply or flagged):
        return False
    done = await modify(app, p, lines, pricing_hash=shown.json()["data"]["pricing_hash"])
    if flagged:
        assert done.status_code == 409 and codes(done) == ["OUT_OF_STOCK"], done.text
    else:
        assert done.status_code == 200, done.text
    return flagged


async def test_preview_and_modify_judge_the_net_per_ingredient_increase_alike(dapp: DbApp) -> None:
    s = await ready_shop(dapp)
    chicken = await item(dapp, s.root, "CHICKEN")
    await recipe(dapp, s.root, s.biryani_small, (chicken, 100))
    await recipe(dapp, s.root, s.biryani_large, (chicken, 100))
    await adjust(dapp, s.root, s.outlet, chicken, 350)
    p = await place(dapp, "+919820000005", (s.biryani_small, 1), (s.biryani_large, 1), shop=s)  # holds 200: 150 free
    both = [(s.biryani_small, 2), (s.biryani_large, 2)]  # +200 together
    assert await _agree(dapp, p, both, apply=True) is True  # refused: nothing written
    assert await _agree(dapp, p, [(s.biryani_small, 1), (s.biryani_large, 2)], apply=False) is False  # +100 alone
    assert await _agree(dapp, p, [(s.biryani_small, 2), (s.biryani_large, 1)], apply=True) is False  # +100: done
    p = Placed(p.shop, p.buyer, p.order_id, await detail(dapp, p.buyer, p.order_id))  # holds 300: 50 free
    # 50 g free < one portion, yet the chicken lines do not grow: adding an untracked drink is never refused
    unchanged = [(s.biryani_small, 2), (s.biryani_large, 1), (s.cola, 1)]
    assert await _agree(dapp, p, unchanged, apply=True) is False
    # the same rule both ways: a shrink and a grow that net to +0 chicken pass too
    p = Placed(p.shop, p.buyer, p.order_id, await detail(dapp, p.buyer, p.order_id))
    swap = [(s.biryani_small, 1), (s.biryani_large, 2), (s.cola, 1)]
    assert await _agree(dapp, p, swap, apply=True) is False
