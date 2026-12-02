"""Coupons over HTTP on Postgres: admin CRUD (StrictInt money, per-type rules, generated / short codes, optimistic
version), validate outcomes (uniform COUPON_INVALID, EXPIRED, MIN_ORDER, scopes, BOGO, stacking), same response shape
and same query count on every path, failure throttle (429 for validate only, masked code in the security log),
outlet-scoped coupon RBAC with real outlets, list cache invalidation, usage report."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.common.static_data.coupons import CODE_ALPHABET, GENERATED_CODE_LENGTH
from app.modules.coupons import validation
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin
from tests.integration.coupon_support import (
    ADMIN,
    CUSTOMER,
    Shop,
    create_coupon,
    customer,
    insert_customers,
    shop,
    sql,
    window,
)

pytestmark = pytest.mark.db
VALIDATE = f"{CUSTOMER}/coupons/validate"


def _cart(s: Shop, *lines: tuple[str, int], outlet: str | None = None, codes: list[str]) -> dict[str, Any]:
    return {
        "outlet_id": outlet or s.outlet,
        "items": [{"variant_id": v, "qty": q} for v, q in lines],
        "codes": codes,
    }


async def _validate(app: DbApp, h: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    resp = await app.client.post(VALIDATE, headers=h, json=body)
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


# ---------------------------------------------------------------- admin
async def test_percent_coupon_with_cap_applies_and_rounds_once(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app)
    await create_coupon(
        db_app, s.root, code="SAVE20CAP", percent_bps=2000, max_discount_paise=10000, min_order_paise=30000
    )
    # 2 x 34900 = 69800 -> 20 % = 13960 -> capped at 10000
    data = await _validate(db_app, h, _cart(s, (s.biryani_large, 2), codes=["save20cap"]))
    assert data["valid"] is True and data["rejected"] == []
    assert (data["items_subtotal_paise"], data["item_discount_paise"], data["payable_paise"]) == (69800, 10000, 59800)
    # 1 x 19900 + 1 x 34900 = 54800 -> 12.5 % (1250 bps) = 6850; split by largest remainder, sums exactly
    await create_coupon(db_app, s.root, code="EIGHTH125", percent_bps=1250)
    data = await _validate(db_app, h, _cart(s, (s.biryani_small, 1), (s.biryani_large, 1), codes=["EIGHTH125"]))
    lines = data["applied"][0]["lines"]
    assert data["item_discount_paise"] == 6850 and sum(line["discount_paise"] for line in lines) == 6850
    assert data["engine_version"] == "coupon-engine/1" and data["rounding_strategy"] == "half_up"


async def test_money_fields_reject_floats_and_per_type_rules(db_app: DbApp) -> None:
    s = await shop(db_app)
    for bad in (
        {"percent_bps": 1000.0},  # float, even integral
        {"percent_bps": "1000"},  # numeric string
        {"percent_bps": 10.5},
        {"percent_bps": 10001},  # > 100 %
        {"percent_bps": 1000, "flat_paise": 500},  # PERCENT with flat
        {"type": "FLAT", "percent_bps": None},  # FLAT without flat_paise
        {"type": "BOGO", "percent_bps": None, "flat_paise": 100},
        {"max_discount_paise": 99.99},
    ):
        await create_coupon(db_app, s.root, expect=422, **bad)
    flat = await create_coupon(db_app, s.root, activate=False, type="FLAT", percent_bps=None, flat_paise=5000)
    assert flat["flat_paise"] == 5000 and flat["percent_bps"] is None and flat["status"] == "DRAFT"


async def test_generated_codes_and_short_code_warning(db_app: DbApp) -> None:
    s = await shop(db_app)
    gen = await create_coupon(db_app, s.root, activate=False)
    assert len(gen["code"]) == GENERATED_CODE_LENGTH and set(gen["code"]) <= set(CODE_ALPHABET)
    resp = await db_app.client.post(
        f"{ADMIN}/coupons", headers=s.root, json={"name": "Short", "type": "FREE_DELIVERY", "code": "abc", **window()}
    )
    assert resp.status_code == 201 and resp.json()["data"]["code"] == "ABC"
    assert "easy to guess" in resp.json()["meta"]["warnings"][0]
    dup = await db_app.client.post(
        f"{ADMIN}/coupons", headers=s.root, json={"name": "Short", "type": "FREE_DELIVERY", "code": "AbC", **window()}
    )
    assert dup.status_code == 409 and dup.json()["errors"][0]["code"] == "COUPON_CODE_TAKEN"


async def test_update_returns_a_reusable_version_and_rejects_stale_ones(db_app: DbApp) -> None:
    """Clients chain edits with the RETURNED version; a stale version is 409 (regression: version never moved)."""
    s = await shop(db_app)
    c = await create_coupon(db_app, s.root, code="VERSIONED1")
    url = f"{ADMIN}/coupons/{c['id']}"
    first = await db_app.client.patch(url, headers=s.root, json={"version": c["version"], "percent_bps": 1500})
    assert first.status_code == 200, first.text
    v1 = first.json()["data"]["version"]
    assert v1 == c["version"] + 1
    second = await db_app.client.patch(url, headers=s.root, json={"version": v1, "percent_bps": 1600})
    assert second.status_code == 200, second.text
    v2 = second.json()["data"]["version"]
    assert v2 == v1 + 1 and second.json()["data"]["percent_bps"] == 1600
    for stale_version in (c["version"], v1):
        stale = await db_app.client.patch(url, headers=s.root, json={"version": stale_version, "percent_bps": 1700})
        assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    stored = await db_fetch(db_app.db, "SELECT version, percent_bps FROM coupons WHERE id = $1", uuid.UUID(c["id"]))
    assert (stored[0]["version"], stored[0]["percent_bps"]) == (v2, 1600)  # the stale edits changed nothing
    bad = await db_app.client.patch(url, headers=s.root, json={"version": v2, "percent_bps": None})
    assert bad.status_code == 422  # PERCENT without percent_bps
    actions = [r["action"] for r in await db_fetch(db_app.db, "SELECT action FROM audit_logs ORDER BY created_at")]
    assert actions[-4:] == ["coupon.create", "coupon.activate", "coupon.update", "coupon.update"]


# ---------------------------------------------------------------- validate outcomes
async def test_validate_outcomes_uniform_and_specific_same_shape(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app)
    await create_coupon(db_app, s.root, code="DRAFTONLY", activate=False)
    await create_coupon(db_app, s.root, code="VIPONLY1", targeted=True)
    await create_coupon(db_app, s.root, code="OTHEROUT", outlet_id=s.other_outlet)
    future = await create_coupon(db_app, s.root, code="FUTURE01", activate=False, **window(-5, 30))
    await sql(db_app.db, "UPDATE coupons SET status = 'ACTIVE' WHERE id = $1", uuid.UUID(future["id"]))
    expired = await create_coupon(db_app, s.root, code="EXPIRED1")
    await sql(
        db_app.db,
        "UPDATE coupons SET valid_from = now() - interval '2 days', valid_to = now() - interval '1 day' WHERE id = $1",
        uuid.UUID(expired["id"]),
    )
    await create_coupon(db_app, s.root, code="MINORDER", min_order_paise=50000)

    shapes = set()
    reasons = {}
    for code in ("NOPE-NOPE", "DRAFTONLY", "VIPONLY1", "OTHEROUT", "FUTURE01", "EXPIRED1", "MINORDER"):
        resp = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.biryani_large, 1), codes=[code]))
        assert resp.status_code == 200
        data = resp.json()["data"]
        shapes.add(tuple(sorted(data)))
        assert data["valid"] is False and data["applied"] == []
        reasons[code] = data["rejected"][0]
    assert len(shapes) == 1
    uniform = {"reason": "COUPON_INVALID", "message": "This code can't be applied.", "detail": {}}
    for code in ("NOPE-NOPE", "DRAFTONLY", "VIPONLY1", "OTHEROUT", "FUTURE01"):
        assert {k: v for k, v in reasons[code].items() if k != "code"} == uniform, code
    assert reasons["EXPIRED1"]["reason"] == "EXPIRED"
    assert reasons["MINORDER"]["reason"] == "MIN_ORDER"
    assert reasons["MINORDER"]["detail"] == {"shortfall_paise": 50000 - 34900}


# The fixed validate pipeline (no location): outlet + DB clock, priced lines, category ancestry, coupon fetch
# (rows + scopes + counters), customer usage (allowlist + active uses; nil UUID when nothing matched).
VALIDATE_STATEMENTS = 6  # 5b: + prior orders across the identity (OrderHistory), on EVERY path


async def _scenario(app: DbApp, s: Shop, outcome: str) -> str:  # noqa: PLR0911 - one branch per outcome
    """Create the coupon for one outcome; returns the code to validate."""
    if outcome == "unknown":
        return "NO-SUCH-CODE"
    if outcome == "inactive":
        await create_coupon(app, s.root, code="CASEDRAFT", activate=False)
        return "CASEDRAFT"
    if outcome == "wrong_outlet":
        await create_coupon(app, s.root, code="CASEOTHER", outlet_id=s.other_outlet)
        return "CASEOTHER"
    if outcome == "not_yet_valid":
        c = await create_coupon(app, s.root, code="CASEFUTURE", activate=False, **window(-5, 30))
        await sql(app.db, "UPDATE coupons SET status = 'ACTIVE' WHERE id = $1", uuid.UUID(c["id"]))
        return "CASEFUTURE"
    if outcome == "expired":
        c = await create_coupon(app, s.root, code="CASEEXPIRED")
        await sql(
            app.db,
            "UPDATE coupons SET valid_from = now() - interval '2 days', valid_to = now() - interval '1 day' "
            "WHERE id = $1",
            uuid.UUID(c["id"]),
        )
        return "CASEEXPIRED"
    if outcome == "min_order":
        await create_coupon(app, s.root, code="CASEMIN", min_order_paise=50000)
        return "CASEMIN"
    if outcome == "no_eligible_items":
        c = await create_coupon(app, s.root, code="CASECOLA")
        put = await app.client.put(
            f"{ADMIN}/coupons/{c['id']}/scopes",
            headers=s.root,
            json={"version": c["version"], "scopes": [{"scope_type": "VARIANT", "target_id": s.cola}]},
        )
        assert put.status_code == 200, put.text
        return "CASECOLA"
    if outcome == "limit_reached":
        c = await create_coupon(app, s.root, code="CASELIMIT", total_usage_limit=1)
        await sql(app.db, "UPDATE coupons SET redeemed_count = 1 WHERE id = $1", uuid.UUID(c["id"]))
        return "CASELIMIT"
    assert outcome == "valid"
    await create_coupon(app, s.root, code="CASEVALID")
    return "CASEVALID"


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("unknown", "COUPON_INVALID"),
        ("inactive", "COUPON_INVALID"),
        ("wrong_outlet", "COUPON_INVALID"),
        ("not_yet_valid", "COUPON_INVALID"),
        ("expired", "EXPIRED"),
        ("min_order", "MIN_ORDER"),
        ("no_eligible_items", "NO_ELIGIBLE_ITEMS"),
        ("limit_reached", "USAGE_LIMIT_REACHED"),
        ("valid", None),
    ],
)
@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
async def test_validate_runs_identical_query_count_for_every_outcome(
    make_db_app: DbAppFactory, outcome: str, reason: str | None, linked: bool
) -> None:
    """
    BLOCKING anti-enumeration gate: the statement count must not depend on whether/why a code applies, NOR on
    whether the customer's identity is linked to deleted accounts (5a-1 tombstones: same single usage statement).
    """
    app = await make_db_app(EXPOSE_DB_HEADERS=True)
    s = await shop(app)
    h, cid = await customer(app)
    if linked:  # two deleted accounts of the same identity (scrubbed rows, as account deletion leaves them)
        ghosts = await insert_customers(app.db, 2)
        await sql(app.db, "UPDATE customers SET deleted_at = now(), phone = NULL WHERE id = ANY($1::uuid[])", ghosts)
        await sql(app.db, "UPDATE customers SET linked_customer_ids = $1::uuid[] WHERE id = $2", ghosts, cid)
    code = await _scenario(app, s, outcome)
    # Warm the auth guard's principal cache: its one-off DB lookup is per token, not per code.
    assert (
        await app.client.post(VALIDATE, headers=h, json=_cart(s, (s.biryani_large, 1), codes=["WARMUP"]))
    ).is_success
    resp = await app.client.post(VALIDATE, headers=h, json=_cart(s, (s.biryani_large, 1), codes=[code]))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    if reason is None:
        assert data["valid"] is True and data["rejected"] == []
    else:
        assert [r["reason"] for r in data["rejected"]] == [reason]
    assert int(resp.headers["X-DB-Query-Count"]) == VALIDATE_STATEMENTS, outcome


async def test_scope_bogo_free_delivery_and_stacking(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app)
    # category scope covers sub-categories: Mains -> Biryani
    await create_coupon(db_app, s.root, code="MAINS50", percent_bps=5000, stackable=True, priority=10)
    scoped = (await db_app.client.get(f"{ADMIN}/coupons?status=ACTIVE", headers=s.root)).json()["data"][0]
    put = await db_app.client.put(
        f"{ADMIN}/coupons/{scoped['id']}/scopes",
        headers=s.root,
        json={"version": scoped["version"], "scopes": [{"scope_type": "CATEGORY", "target_id": s.mains_cat}]},
    )
    assert put.status_code == 200, put.text
    data = await _validate(db_app, h, _cart(s, (s.biryani_small, 1), (s.cola, 2), codes=["MAINS50"]))
    assert data["item_discount_paise"] == 9950  # half of 19900; cola untouched
    assert [line["line_no"] for line in data["applied"][0]["lines"]] == [1]
    only_cola = await _validate(db_app, h, _cart(s, (s.cola, 1), codes=["MAINS50"]))
    assert only_cola["rejected"][0]["reason"] == "NO_ELIGIBLE_ITEMS"

    # BOGO: units 34900, 19900, 19900 -> pairs (34900, 19900) + leftover 19900 -> 19900 free
    await create_coupon(db_app, s.root, code="BOGOBIRY", type="BOGO", percent_bps=None)
    bogo = await _validate(db_app, h, _cart(s, (s.biryani_small, 2), (s.biryani_large, 1), codes=["BOGOBIRY"]))
    assert bogo["item_discount_paise"] == 19900

    # stacking: MAINS50 (stackable, priority 10) then a stackable flat on the REMAINING base
    await create_coupon(db_app, s.root, code="FLAT20K", type="FLAT", percent_bps=None, flat_paise=20000, stackable=True)
    stack = await _validate(db_app, h, _cart(s, (s.biryani_small, 1), codes=["FLAT20K", "MAINS50"]))
    assert [a["code"] for a in stack["applied"]] == ["MAINS50", "FLAT20K"]
    assert stack["item_discount_paise"] == 19900 and stack["payable_paise"] == 0  # 9950 + capped 9950
    dup = await _validate(db_app, h, _cart(s, (s.biryani_small, 1), codes=["MAINS50", "mains50"]))
    assert dup["rejected"][0]["reason"] == "DUPLICATE_CODE"


async def test_free_delivery_uses_the_zone_fee(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app)
    ring = [[77.60, 12.94], [77.68, 12.94], [77.68, 13.00], [77.60, 13.00], [77.60, 12.94]]
    zone = await db_app.client.post(
        f"{ADMIN}/outlets/{s.outlet}/zones",
        headers=s.root,
        json={
            "name": "Core",
            "area": {"type": "Polygon", "coordinates": [ring]},
            "fee_paise": 4000,
            "min_order_paise": 0,
            "eta_minutes": 30,
        },
    )
    assert zone.status_code == 201, zone.text
    await create_coupon(db_app, s.root, code="FREEDEL1", type="FREE_DELIVERY", percent_bps=None)
    body = {**_cart(s, (s.cola, 1), codes=["FREEDEL1"]), "lat": 12.9719, "lng": 77.6412}
    data = await _validate(db_app, h, body)
    assert (data["delivery_fee_paise"], data["delivery_discount_paise"], data["item_discount_paise"]) == (4000, 4000, 0)
    assert data["payable_paise"] == 5000


# ---------------------------------------------------------------- throttle
async def test_failed_validations_are_throttled_per_customer_with_masked_logs(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, customer_id = await customer(db_app)
    await create_coupon(db_app, s.root, code="MINORDER", min_order_paise=99999)
    for _ in range(12):  # cart failures (MIN_ORDER) never count towards the lockout
        resp = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.cola, 1), codes=["MINORDER"]))
        assert resp.status_code == 200
    with capture_logs() as logs:
        for i in range(10):  # code failures (unknown codes) do
            resp = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.cola, 1), codes=[f"GUESS{i:04d}"]))
            assert resp.status_code == 200
        locked = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.cola, 1), codes=["MINORDER"]))
    assert locked.status_code == 429 and locked.json()["errors"][0]["code"] == "COUPON_VALIDATION_LOCKED"
    assert int(locked.headers["Retry-After"]) > 0

    failures = [e for e in logs if e["event"] == "security.coupon_validation_failed"]
    assert len(failures) == 10
    for i, entry in enumerate(failures):
        assert entry["log_level"] == "info" and entry["customer_id"] == str(customer_id)
        assert entry["codes"] == ["GU***"]  # masked: first 2 characters only
        assert entry["reasons"] == ["NOT_FOUND"]  # internal reason in the log, never in the response
        assert f"GUESS{i:04d}" not in repr(entry) and "UESS" not in repr(entry)
    lock_events = [e for e in logs if e["event"] == "security.coupon_validation_locked"]
    assert len(lock_events) == 1 and lock_events[0]["by"] == ["customer", "ip"]
    assert not any("GUESS" in repr(e) for e in logs)

    # only validate is locked
    assert (await db_app.client.get(f"{CUSTOMER}/outlets/{s.outlet}/coupons")).status_code == 200


async def test_enumeration_is_still_throttled_while_redis_is_down(
    db_app: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(validation, "_PROCESS_FALLBACK", None)  # a fresh per-worker fallback for this test
    s = await shop(db_app)
    h, _ = await customer(db_app)
    db_app.redis_server.connected = False  # Redis outage: auth + rate limiter fail open, the lockout must not
    try:
        with capture_logs() as logs:
            for i in range(10):
                resp = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.cola, 1), codes=[f"ENUM{i:04d}"]))
                assert resp.status_code == 200, resp.text
            locked = await db_app.client.post(VALIDATE, headers=h, json=_cart(s, (s.cola, 1), codes=["ENUM9999"]))
    finally:
        db_app.redis_server.connected = True
    assert locked.status_code == 429 and locked.json()["errors"][0]["code"] == "COUPON_VALIDATION_LOCKED"
    assert any(e["event"] == "coupon_throttle.redis_unavailable" for e in logs)


# ---------------------------------------------------------------- RBAC with real outlets
async def test_outlet_scoped_coupon_admin(db_app: DbApp) -> None:
    s = await shop(db_app)
    mgr = await seed_admin(db_app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", uuid.UUID(s.outlet))])
    for perm in ("coupon:create", "coupon:update"):
        await sql(
            db_app.db,
            "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect, outlet_id) "
            "VALUES (gen_random_uuid(), $1, $2, 'ALLOW', $3)",
            mgr,
            perm,
            uuid.UUID(s.outlet),
        )
    m = bearer((await login_admin(db_app.client, email="mgr@example.com"))["access_token"])

    own = await create_coupon(db_app, m, code="OUTLETA01", outlet_id=s.outlet)
    assert own["outlet_id"] == s.outlet
    await create_coupon(db_app, m, code="OUTLETB01", outlet_id=s.other_outlet, expect=403)
    await create_coupon(db_app, m, code="GLOBAL001", expect=403)  # global coupon needs a global grant

    other = await create_coupon(db_app, s.root, code="ROOTB0001", outlet_id=s.other_outlet)
    glob = await create_coupon(db_app, s.root, code="ROOTGLOB1")
    # outside the caller's read scope -> 404 (B's coupon, and global coupons need a global read grant)
    assert (await db_app.client.get(f"{ADMIN}/coupons/{other['id']}", headers=m)).status_code == 404
    assert (await db_app.client.get(f"{ADMIN}/coupons/{glob['id']}", headers=m)).status_code == 404
    listed = (await db_app.client.get(f"{ADMIN}/coupons", headers=m)).json()["data"]
    assert [c["code"] for c in listed] == ["OUTLETA01"]
    patch = await db_app.client.patch(
        f"{ADMIN}/coupons/{other['id']}", headers=m, json={"version": other["version"], "name": "hijack"}
    )
    assert patch.status_code == 404
    # delete not granted even for own outlet
    gone = await db_app.client.delete(f"{ADMIN}/coupons/{own['id']}?version={own['version']}", headers=m)
    assert gone.status_code == 403


async def test_global_coupon_is_indistinguishable_from_a_missing_one_for_a_scoped_admin(db_app: DbApp) -> None:
    """An outlet-scoped admin (read + update + delete at outlet A only) gets the SAME 404 for a global coupon as for
    an id that does not exist, on every route: never a 403 that would confirm the coupon exists."""
    s = await shop(db_app)
    mgr = await seed_admin(db_app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", uuid.UUID(s.outlet))])
    for perm in ("coupon:update", "coupon:delete"):
        await sql(
            db_app.db,
            "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect, outlet_id) "
            "VALUES (gen_random_uuid(), $1, $2, 'ALLOW', $3)",
            mgr,
            perm,
            uuid.UUID(s.outlet),
        )
    m = bearer((await login_admin(db_app.client, email="mgr@example.com"))["access_token"])
    glob = await create_coupon(db_app, s.root, code="GLOBALHIDE")
    v = glob["version"]

    def calls(coupon_id: str) -> list[tuple[str, str, dict[str, Any] | None]]:
        base = f"{ADMIN}/coupons/{coupon_id}"
        return [
            ("GET", base, None),
            ("PATCH", base, {"version": v, "name": "hijack"}),
            ("POST", f"{base}/activate", {"version": v}),
            ("POST", f"{base}/deactivate", {"version": v}),
            ("DELETE", f"{base}?version={v}", None),
            ("GET", f"{base}/scopes", None),
            ("PUT", f"{base}/scopes", {"version": v, "scopes": []}),
            ("GET", f"{base}/allowlist", None),
            ("POST", f"{base}/allowlist", {"customer_ids": [str(uuid.uuid4())]}),
            ("POST", f"{base}/allowlist/remove", {"customer_ids": [str(uuid.uuid4())]}),
        ]

    for (method, url, body), (_, missing_url, _) in zip(calls(glob["id"]), calls(str(uuid.uuid4())), strict=True):
        hidden = await db_app.client.request(method, url, headers=m, json=body)
        missing = await db_app.client.request(method, missing_url, headers=m, json=body)
        assert hidden.status_code == missing.status_code == 404, (method, url, hidden.text)
        strip = {"request_id"}
        assert {k: v for k, v in hidden.json().items() if k != "meta"} == {
            k: v for k, v in missing.json().items() if k != "meta"
        }
        assert set(hidden.json()["meta"]) <= strip
    stored = await db_fetch(
        db_app.db, "SELECT name, status, deleted_at FROM coupons WHERE id = $1", uuid.UUID(glob["id"])
    )
    assert (stored[0]["name"], stored[0]["status"], stored[0]["deleted_at"]) == ("Test coupon", "ACTIVE", None)


# ---------------------------------------------------------------- listing + cache
async def test_public_list_cache_is_invalidated_by_admin_writes(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, cust_id = await customer(db_app)
    url = f"{CUSTOMER}/outlets/{s.outlet}/coupons"
    a = await create_coupon(db_app, s.root, code="PUBLIC001", outlet_id=s.outlet)
    await create_coupon(db_app, s.root, code="GLOBALPUB")
    await create_coupon(db_app, s.root, code="ELSEWHERE", outlet_id=s.other_outlet)
    vip = await create_coupon(db_app, s.root, code="VIPCODE01", targeted=True)

    first = await db_app.client.get(url)
    assert first.json()["meta"]["cache"] == "miss"
    assert sorted(c["code"] for c in first.json()["data"]) == ["GLOBALPUB", "PUBLIC001"]
    assert (await db_app.client.get(url)).json()["meta"]["cache"] == "hit"

    off = await db_app.client.post(
        f"{ADMIN}/coupons/{a['id']}/deactivate", headers=s.root, json={"version": a["version"]}
    )
    assert off.status_code == 200
    after = await db_app.client.get(url)
    assert after.json()["meta"]["cache"] == "miss" and [c["code"] for c in after.json()["data"]] == ["GLOBALPUB"]

    add = await db_app.client.post(
        f"{ADMIN}/coupons/{vip['id']}/allowlist", headers=s.root, json={"customer_ids": [str(cust_id)]}
    )
    assert add.status_code == 200
    mine = await db_app.client.get(f"{CUSTOMER}/coupons/mine", headers=h, params={"outlet_id": s.outlet})
    assert sorted(c["code"] for c in mine.json()["data"]) == ["GLOBALPUB", "VIPCODE01"]
    allow = await db_app.client.get(f"{ADMIN}/coupons/{vip['id']}/allowlist", headers=s.root)
    assert allow.json()["data"][0]["phone_masked"] != "+919876543201"
    vip_ok = await _validate(db_app, h, _cart(s, (s.cola, 1), codes=["VIPCODE01"]))
    assert vip_ok["valid"] is True


async def test_usage_report(db_app: DbApp) -> None:
    s = await shop(db_app)
    _, cust_id = await customer(db_app)
    c = await create_coupon(db_app, s.root, code="REPORTED1")
    for i, amount in enumerate((1000, 2500)):
        await sql(
            db_app.db,
            "INSERT INTO coupon_redemptions (id, coupon_id, customer_id, order_ref, idempotency_key, state, "
            "item_discount_paise, delivery_discount_paise, amount_paise, engine_version, rounding_strategy, "
            "expires_at, redeemed_at) VALUES (gen_random_uuid(), $1, $2, $3, $3, 'REDEEMED', $4, 0, $4, "
            "'coupon-engine/1', 'half_up', now(), now())",
            uuid.UUID(c["id"]),
            cust_id,
            f"ORD-{i}",
            amount,
        )
    report = (await db_app.client.get(f"{ADMIN}/coupons/report", headers=s.root)).json()["data"]
    assert (report["total_redemptions"], report["total_discount_paise"]) == (2, 3500)
    assert report["top_coupons"][0] == {
        "code": "REPORTED1",
        "redemptions": 2,
        "discount_paise": 3500,
        "any_over_limit": False,
    }
    assert sum(d["redemptions"] for d in report["by_day"]) == 2
