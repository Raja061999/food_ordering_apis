"""Catalog on Postgres: tree rules (cycle, depth, cascade), product/variant/publish flow, customer list (<= 3
queries, cache MISS then HIT, invalidation after admin edits), trigram search, keyset pagination, combos (Composite
availability), concurrent overrides (optimistic lock), outlet-scoped price management."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.common.static_data.catalog import ProductSort
from app.modules.catalog.read_repository import ProductQuery, ProductReadRepository
from scripts.explain_catalog import capture
from tests.conftest import DbApp
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin, seed_outlet

pytestmark = pytest.mark.db
CAT = "/api/v1/admin/catalog"
ADMIN = "/api/v1/admin"
CUSTOMER = "/api/v1/customer"


async def _root(app: DbApp) -> dict[str, str]:
    await seed_admin(app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    return bearer((await login_admin(app.client, email="root@example.com"))["access_token"])


async def _category(app: DbApp, h: dict[str, str], name: str, parent: str | None = None) -> str:
    resp = await app.client.post(f"{CAT}/categories", headers=h, json={"name": name, "parent_id": parent})
    assert resp.status_code == 201, resp.text
    return _find(resp.json()["data"], name)


def _find(tree: list[dict[str, Any]], name: str) -> str:
    for node in tree:
        if node["name"] == name:
            return str(node["id"])
        found = _find(node["children"], name) if node["children"] else ""
        if found:
            return found
    return ""


def _variant(sku: str, label: str, price: int, grams: int | None = None) -> dict[str, Any]:
    return {
        "sku": sku,
        "label": label,
        "weight_grams": grams,
        "price_paise": price,
        "mrp_paise": price + 2000,
        "cost_paise": price // 2,
    }


async def _product(
    app: DbApp,
    h: dict[str, str],
    category: str,
    name: str,
    variants: list[dict[str, Any]],
    *,
    veg: bool = False,
    kind: str = "SIMPLE",
    publish: bool = True,
) -> dict[str, Any]:
    resp = await app.client.post(
        f"{CAT}/products",
        headers=h,
        json={
            "category_id": category,
            "name": name,
            "is_veg": veg,
            "kind": kind,
            "hsn_code": "9963",
            "tax_class": "RESTAURANT_SERVICE",
            "variants": variants,
        },
    )
    assert resp.status_code == 201, resp.text
    product: dict[str, Any] = resp.json()["data"]
    if publish:
        pub = await app.client.post(f"{CAT}/products/{product['id']}/publish", headers=h)
        assert pub.status_code == 200, pub.text
        product = pub.json()["data"]
    return product


async def _biryani_setup(app: DbApp) -> tuple[dict[str, str], str, dict[str, Any]]:
    root = await _root(app)
    outlet = str(await seed_outlet(app.db))
    mains = await _category(app, root, "Mains")
    biryani_cat = await _category(app, root, "Biryani", mains)
    biryani = await _product(
        app,
        root,
        biryani_cat,
        "Chicken Dum Biryani",
        [_variant("BIR-CHK-200", "200 g", 19900, 200), _variant("BIR-CHK-500", "500 g", 34900, 500)],
    )
    return root, outlet, biryani


def names(resp: Any) -> list[str]:
    return [i["name"] for i in resp.json()["data"]["items"]]


def _list(app: DbApp, outlet: str, **params: Any) -> Any:
    return app.client.get(f"{CUSTOMER}/outlets/{outlet}/products", params=params)


# ---------------------------------------------------------------- tree
async def test_category_cycle_and_depth(db_app: DbApp) -> None:
    root = await _root(db_app)
    a = await _category(db_app, root, "AA")
    b = await _category(db_app, root, "BB", a)
    c = await _category(db_app, root, "CC", b)
    d = await _category(db_app, root, "DD", c)  # depth 4 = max

    for target in (a, d):  # under itself / under a descendant
        resp = await db_app.client.patch(f"{CAT}/categories/{a}", headers=root, json={"parent_id": target})
        assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "CATEGORY_CYCLE"
    too_deep = await db_app.client.post(f"{CAT}/categories", headers=root, json={"name": "EE", "parent_id": d})
    assert too_deep.status_code == 422 and too_deep.json()["errors"][0]["code"] == "CATEGORY_TOO_DEEP"
    x = await _category(db_app, root, "XX")
    await _category(db_app, root, "YY", x)  # X subtree height 2
    move = await db_app.client.patch(f"{CAT}/categories/{x}", headers=root, json={"parent_id": c})  # 3 + 2 > 4
    assert move.status_code == 422
    ok = await db_app.client.patch(f"{CAT}/categories/{x}", headers=root, json={"parent_id": b})  # 2 + 2 = 4
    assert ok.status_code == 200

    # deactivate cascades; delete refuses non-empty
    off = await db_app.client.patch(f"{CAT}/categories/{b}", headers=root, json={"is_active": False})
    assert off.status_code == 200
    rows = await db_fetch(db_app.db, "SELECT name, is_active FROM categories ORDER BY name")
    assert {r["name"]: r["is_active"] for r in rows} == {
        "AA": True,
        "BB": False,
        "CC": False,
        "DD": False,
        "XX": False,
        "YY": False,
    }
    child_on = await db_app.client.patch(f"{CAT}/categories/{c}", headers=root, json={"is_active": True})
    assert child_on.status_code == 409
    not_empty = await db_app.client.delete(f"{CAT}/categories/{a}", headers=root)
    assert not_empty.status_code == 409 and not_empty.json()["errors"][0]["code"] == "CATEGORY_NOT_EMPTY"


async def test_concurrent_opposite_moves_cannot_create_a_cycle(db_app: DbApp) -> None:
    root = await _root(db_app)
    a = await _category(db_app, root, "AA")
    b = await _category(db_app, root, "BB")
    r1, r2 = await asyncio.gather(
        db_app.client.patch(f"{CAT}/categories/{a}", headers=root, json={"parent_id": b}),
        db_app.client.patch(f"{CAT}/categories/{b}", headers=root, json={"parent_id": a}),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]


# ---------------------------------------------------------------- publish + customer reads
async def test_publish_rules(db_app: DbApp) -> None:
    root = await _root(db_app)
    cat = await _category(db_app, root, "Mains")
    draft = await _product(db_app, root, cat, "Empty", [], publish=False)
    resp = await db_app.client.post(f"{CAT}/products/{draft['id']}/publish", headers=root)
    assert resp.status_code == 422 and "no active variant" in resp.json()["message"]
    bad = await db_app.client.post(
        f"{CAT}/products/{draft['id']}/variants", headers=root, json={**_variant("E-1", "1", 500), "mrp_paise": 400}
    )
    assert bad.status_code == 422  # price > MRP
    dup = await db_app.client.post(
        f"{CAT}/products",
        headers=root,
        json={
            "category_id": cat,
            "name": "Dup",
            "is_veg": True,
            "hsn_code": "9963",
            "tax_class": "RESTAURANT_SERVICE",
            "variants": [_variant("E-2", "1", 500)],
        },
    )
    assert dup.status_code == 201
    again = await db_app.client.post(
        f"{CAT}/products/{draft['id']}/variants", headers=root, json=_variant("E-2", "1", 500)
    )
    assert again.status_code == 409  # SKU taken


async def test_customer_list_queries_cache_and_invalidation(db_app: DbApp) -> None:
    root, outlet, biryani = await _biryani_setup(db_app)

    miss = await _list(db_app, outlet)
    assert miss.status_code == 200, miss.text
    assert miss.headers["x-cache"] == "MISS" and int(miss.headers["x-db-query-count"]) <= 4  # + the stock overlay
    item = miss.json()["data"]["items"][0]
    assert item["name"] == "Chicken Dum Biryani" and item["from_price_paise"] == 19900
    assert [v["label"] for v in item["variants"]] == ["200 g", "500 g"]

    hit = await _list(db_app, outlet)
    # 8c-3a: the cached payload costs 0; the stock overlay is applied fresh (+1 statement, any page size)
    assert hit.headers["x-cache"] == "HIT" and hit.headers["x-db-query-count"] == "1"
    assert hit.json()["data"] == miss.json()["data"]

    # admin edits the catalog price -> global version bump -> next read is a MISS with the new price
    v200 = biryani["variants"][0]["id"]
    edit = await db_app.client.patch(
        f"{CAT}/products/{biryani['id']}/variants/{v200}", headers=root, json={"price_paise": 18900}
    )
    assert edit.status_code == 200
    after = await _list(db_app, outlet)
    assert after.headers["x-cache"] == "MISS" and after.json()["data"]["items"][0]["from_price_paise"] == 18900

    # an override at THIS outlet invalidates only this outlet
    other = str(await seed_outlet(db_app.db))
    assert (await _list(db_app, other)).headers["x-cache"] == "MISS"
    assert (await _list(db_app, other)).headers["x-cache"] == "HIT"
    ov = await db_app.client.put(
        f"{ADMIN}/outlets/{outlet}/overrides/{v200}", headers=root, json={"price_paise": 17900}
    )
    assert ov.status_code == 200 and ov.json()["data"]["effective_price_paise"] == 17900
    mine = await _list(db_app, outlet)
    assert mine.headers["x-cache"] == "MISS" and mine.json()["data"]["items"][0]["from_price_paise"] == 17900
    theirs = await _list(db_app, other)
    assert theirs.headers["x-cache"] == "HIT" and theirs.json()["data"]["items"][0]["from_price_paise"] == 18900

    # unpublish hides it everywhere
    await db_app.client.post(f"{CAT}/products/{biryani['id']}/unpublish", headers=root)
    assert (await _list(db_app, outlet)).json()["data"]["items"] == []


async def test_detail_menu_and_negative_cache(db_app: DbApp) -> None:
    _, outlet, biryani = await _biryani_setup(db_app)
    by_slug = await db_app.client.get(f"{CUSTOMER}/outlets/{outlet}/products/chicken-dum-biryani")
    assert by_slug.status_code == 200 and by_slug.json()["data"]["id"] == biryani["id"]
    assert by_slug.json()["data"]["category"]["name"] == "Biryani"
    missing = f"{CUSTOMER}/outlets/{outlet}/products/no-such-thing"
    assert (await db_app.client.get(missing)).headers["x-cache"] == "MISS"
    second = await db_app.client.get(missing)
    assert second.status_code == 404 and second.headers["x-cache"] == "HIT"  # negatively cached
    assert second.headers["x-db-query-count"] == "0"

    menu = await db_app.client.get(f"{CUSTOMER}/outlets/{outlet}/menu", params={"include_products": True})
    assert menu.status_code == 200 and int(menu.headers["x-db-query-count"]) <= 4  # + the stock overlay
    mains = menu.json()["data"]["categories"][0]
    assert mains["name"] == "Mains" and mains["from_price_paise"] == 19900 and mains["product_count"] == 1
    assert mains["children"][0]["products"][0]["name"] == "Chicken Dum Biryani"

    unknown_outlet = await db_app.client.get(f"{CUSTOMER}/outlets/{uuid.uuid4()}/products")
    assert unknown_outlet.status_code == 404


async def test_search_filters_and_keyset(db_app: DbApp) -> None:
    root = await _root(db_app)
    outlet = str(await seed_outlet(db_app.db))
    mains = await _category(db_app, root, "Mains")
    rice = await _category(db_app, root, "Rice", mains)
    drinks = await _category(db_app, root, "Drinks")
    await _product(db_app, root, rice, "Veg Biryani", [_variant("VB-1", "Reg", 14900)], veg=True)
    await _product(db_app, root, rice, "Chicken Biryani", [_variant("CB-1", "Reg", 19900)])
    await _product(db_app, root, mains, "Paneer Tikka", [_variant("PT-1", "Reg", 22900)], veg=True)
    await _product(db_app, root, drinks, "Masala Chaas", [_variant("MC-1", "Reg", 4900)], veg=True)
    await _product(db_app, root, drinks, "Fresh Lime Soda", [_variant("FL-1", "Reg", 6900)], veg=True)

    assert names(await _list(db_app, outlet, q="biry")) == ["Chicken Biryani", "Veg Biryani"]
    fuzzy = await _list(db_app, outlet, q="biriyani", sort="relevance")  # typo: trigram similarity
    assert "Veg Biryani" in names(fuzzy)
    assert names(await _list(db_app, outlet, category_id=mains)) == ["Chicken Biryani", "Paneer Tikka", "Veg Biryani"]
    assert names(await _list(db_app, outlet, veg="false")) == ["Chicken Biryani"]
    assert names(await _list(db_app, outlet, min_price=10000, max_price=20000)) == ["Chicken Biryani", "Veg Biryani"]
    assert names(await _list(db_app, outlet, sort="price_desc", limit=2)) == ["Paneer Tikka", "Chicken Biryani"]

    # keyset: walk every sort two at a time; no duplicates, nothing missing, same order as one big page
    for sort in ("name", "price_asc", "price_desc", "newest"):
        full = names(await _list(db_app, outlet, sort=sort, limit=50))
        seen: list[str] = []
        cursor = None
        while True:
            page = await _list(db_app, outlet, sort=sort, limit=2, **({"cursor": cursor} if cursor else {}))
            seen += names(page)
            cursor = page.json()["data"]["next_cursor"]
            if not cursor:
                break
        assert seen == full and len(full) == 5, sort
    bad = await _list(db_app, outlet, sort="price_asc", cursor="nonsense")
    assert bad.status_code == 422
    assert (await _list(db_app, outlet, limit=51)).status_code == 422  # page size capped


async def test_combo_price_saving_and_availability(db_app: DbApp) -> None:
    root, outlet, biryani = await _biryani_setup(db_app)
    drinks = await _category(db_app, root, "Drinks")
    coke = await _product(db_app, root, drinks, "Coke", [_variant("COKE-300", "300 ml", 4000)], veg=True)
    combo = await _product(
        db_app, root, drinks, "Biryani Meal", [_variant("MEAL-1", "Meal", 21900)], kind="COMBO", publish=False
    )
    no_items = await db_app.client.post(f"{CAT}/products/{combo['id']}/publish", headers=root)
    assert no_items.status_code == 422
    items = [
        {"variant_id": biryani["variants"][0]["id"], "qty": 1},
        {"variant_id": coke["variants"][0]["id"], "qty": 1},
    ]
    assert (
        await db_app.client.put(f"{CAT}/products/{combo['id']}/combo-items", headers=root, json={"items": items})
    ).status_code == 200
    assert (await db_app.client.post(f"{CAT}/products/{combo['id']}/publish", headers=root)).status_code == 200

    detail = (await db_app.client.get(f"{CUSTOMER}/outlets/{outlet}/products/{combo['id']}")).json()["data"]
    assert detail["type"] == "combo" and detail["price_paise"] == 21900
    assert detail["components_total_paise"] == 23900 and detail["saving_paise"] == 2000

    # coke sold out at this outlet -> the combo is unavailable there (list + detail)
    await db_app.client.put(
        f"{ADMIN}/outlets/{outlet}/overrides/{coke['variants'][0]['id']}", headers=root, json={"is_available": False}
    )
    listed = {i["name"]: i for i in (await _list(db_app, outlet)).json()["data"]["items"]}
    assert listed["Biryani Meal"]["is_available"] is False and listed["Coke"]["is_available"] is False
    assert listed["Chicken Dum Biryani"]["is_available"] is True
    detail = (await db_app.client.get(f"{CUSTOMER}/outlets/{outlet}/products/{combo['id']}")).json()["data"]
    assert detail["is_available"] is False and detail["from_price_paise"] is None


# ---------------------------------------------------------------- overrides: concurrency + scope
async def test_concurrent_override_updates(db_app: DbApp) -> None:
    root, outlet, biryani = await _biryani_setup(db_app)
    variant = biryani["variants"][0]["id"]
    url = f"{ADMIN}/outlets/{outlet}/overrides/{variant}"
    first = await db_app.client.put(url, headers=root, json={"price_paise": 19000})
    assert first.json()["data"]["version"] == 1

    prices = [18000 + i * 10 for i in range(8)]
    results = await asyncio.gather(*(db_app.client.put(url, headers=root, json={"price_paise": p}) for p in prices))
    assert [r.status_code for r in results] == [200] * 8  # losers re-read and re-applied (@retry_on_conflict)
    row = (await db_fetch(db_app.db, "SELECT price_paise, version FROM outlet_variant_overrides"))[0]
    assert row["version"] == 9 and row["price_paise"] in prices  # every write applied exactly once

    stale = await db_app.client.put(url, headers=root, json={"price_paise": 17000, "version": 1})
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    fresh = await db_app.client.put(url, headers=root, json={"price_paise": 17000, "version": 9})
    assert fresh.status_code == 200 and fresh.json()["data"]["version"] == 10
    over_mrp = await db_app.client.put(url, headers=root, json={"price_paise": 99999})
    assert over_mrp.status_code == 422
    audits = await db_fetch(db_app.db, "SELECT count(*) AS n FROM audit_logs WHERE action = 'outlet_override.set'")
    assert audits[0]["n"] == 10  # one audit row per successful write, none for retried attempts


async def test_override_scope_manager_a_vs_b(db_app: DbApp) -> None:
    _, outlet_a, biryani = await _biryani_setup(db_app)
    outlet_b = str(await seed_outlet(db_app.db))
    await seed_admin(db_app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", uuid.UUID(outlet_a))])
    mgr = bearer((await login_admin(db_app.client, email="mgr@example.com"))["access_token"])
    variant = biryani["variants"][0]["id"]

    mine = await db_app.client.put(
        f"{ADMIN}/outlets/{outlet_a}/overrides/{variant}", headers=mgr, json={"is_available": False}
    )
    assert mine.status_code == 200
    theirs = await db_app.client.put(
        f"{ADMIN}/outlets/{outlet_b}/overrides/{variant}", headers=mgr, json={"is_available": False}
    )
    assert theirs.status_code == 403
    # the global catalog itself is head-office only
    edit = await db_app.client.patch(f"{CAT}/products/{biryani['id']}", headers=mgr, json={"name": "Hijacked"})
    assert edit.status_code == 403


# ---------------------------------------------------------------- plan regression
async def test_partial_index_predicates_are_literals(db_app: DbApp) -> None:
    """
    asyncpg reuses prepared statements and Postgres may switch them to a GENERIC plan, where a bind-param
    `status = $1` cannot prove a partial index's `WHERE status = 'PUBLISHED'`, silently disabling it (measured on
    5k products: search fell back to a Seq Scan, docs/INDEXES.md). The emitted SQL must carry those predicates as
    literals.
    """
    _, outlet, _ = await _biryani_setup(db_app)
    engine = create_async_engine(db_app.db.admin_url)
    try:
        async with engine.connect() as conn:
            for query in (ProductQuery(sort=ProductSort.NAME), ProductQuery(q="biryani", sort=ProductSort.RELEVANCE)):

                async def run(session: AsyncSession, q: ProductQuery = query) -> Any:
                    return await ProductReadRepository(session).list_products(uuid.UUID(outlet), q)

                statements = [sql for sql, _ in await capture(conn, run)]
                assert "outlets.status = 'ACTIVE'" in statements[0]
                assert "products.status = 'PUBLISHED'" in statements[1]
                assert "products.deleted_at IS NULL" in statements[1]
    finally:
        await engine.dispose()
