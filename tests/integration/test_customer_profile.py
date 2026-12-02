"""Customer profile on a real Postgres: view / update (no phone / email through PATCH), contact change (OTP to the NEW
contact, identical answer whether or not it is taken, uniqueness decided at confirm -> 409, every other session
revoked, security log), and account deletion (re-auth required, ports consulted, tombstones, carts / addresses
removed, identifiers freed, tokens dead)."""

from __future__ import annotations

import uuid

import httpx
import pytest
from structlog.testing import capture_logs

from app.modules.customers import ports
from app.modules.customers.identity import tombstone_hash
from tests.conftest import DbApp, make_settings
from tests.integration.auth_helpers import CUSTOMER as AUTH
from tests.integration.auth_helpers import PASSWORD, bearer, otp_from_mailbox, register_customer
from tests.integration.cart_support import ADDRESSES, CART, PROFILE, address_body, db_rows, db_val, item
from tests.integration.coupon_support import CUSTOMER, customer, insert_coupon, shop, sql
from tests.integration.order_support import insert_order

pytestmark = pytest.mark.db
A, B, NEW = "+919876543201", "+919876543202", "+919811112222"


async def test_view_and_update_profile(db_app: DbApp) -> None:
    h, _ = await customer(db_app, phone=A)
    got = (await db_app.client.get(PROFILE, headers=h)).json()["data"]
    assert (got["phone"], got["diet_preference"], got["allergens"]) == (A, None, [])
    resp = await db_app.client.patch(
        PROFILE,
        headers=h,
        json={"name": "Priya S", "diet_preference": "VEG", "allergens": ["PEANUT", "MILK", "PEANUT"]},
    )
    assert resp.status_code == 200
    assert (resp.json()["data"]["diet_preference"], resp.json()["data"]["allergens"]) == ("VEG", ["MILK", "PEANUT"])
    assert resp.headers["Cache-Control"] == "no-store"
    for sneaky in ({"email": "x@example.com"}, {"phone": NEW}, {"allergens": ["GLITTER"]}, {"diet_preference": "x"}):
        assert (await db_app.client.patch(PROFILE, headers=h, json=sneaky)).status_code == 422, sneaky


async def test_contact_change_does_not_reveal_taken_numbers_and_decides_at_confirm(db_app: DbApp) -> None:
    ha, _ = await customer(db_app, phone=A)
    await customer(db_app, phone=B)  # B is registered
    free = await db_app.client.post(f"{PROFILE}/contact-change", headers=ha, json={"channel": "phone", "value": NEW})
    taken = await db_app.client.post(f"{PROFILE}/contact-change", headers=ha, json={"channel": "phone", "value": B})
    assert free.status_code == taken.status_code == 202

    def strip(resp: httpx.Response) -> dict[str, object]:
        return {k: v for k, v in resp.json()["data"].items() if k != "sent_to"}

    assert strip(free) == strip(taken)  # same body except the masked destination itself
    code = await otp_from_mailbox(db_app.client, B)  # the code really went to the NEW (taken) number
    conflict = await db_app.client.post(
        f"{PROFILE}/contact-change/confirm", headers=ha, json={"channel": "phone", "value": B, "code": code}
    )
    assert conflict.status_code == 409  # uniqueness decided only now, after the OTP proved control


async def test_contact_change_revokes_other_sessions_and_logs(db_app: DbApp) -> None:
    first = await register_customer(db_app.client, phone=A)
    second = (await db_app.client.post(f"{AUTH}/login", json={"identifier": A, "password": PASSWORD})).json()["data"]
    h = bearer(first["access_token"])
    await db_app.client.post(f"{PROFILE}/contact-change", headers=h, json={"channel": "phone", "value": NEW})
    code = await otp_from_mailbox(db_app.client, NEW)
    with capture_logs() as logs:
        resp = await db_app.client.post(
            f"{PROFILE}/contact-change/confirm", headers=h, json={"channel": "phone", "value": NEW, "code": code}
        )
    assert resp.status_code == 200
    fresh = resp.json()["data"]
    assert (await db_app.client.get(PROFILE, headers=bearer(fresh["access_token"]))).json()["data"]["phone"] == NEW
    for old in (first, second):  # EVERY other session (and this one's old tokens) is dead
        r = await db_app.client.get(PROFILE, headers=bearer(old["access_token"]))
        assert r.status_code == 401
    event = next(e for e in logs if e["event"] == "security.contact_changed")
    assert NEW not in str(event) and A not in str(event)  # masked


async def test_a_code_requested_by_another_account_cannot_be_used(db_app: DbApp) -> None:
    ha, _ = await customer(db_app, phone=A)
    hb, _ = await customer(db_app, phone=B)
    await db_app.client.post(f"{PROFILE}/contact-change", headers=hb, json={"channel": "phone", "value": NEW})
    code = await otp_from_mailbox(db_app.client, NEW)
    steal = await db_app.client.post(
        f"{PROFILE}/contact-change/confirm", headers=ha, json={"channel": "phone", "value": NEW, "code": code}
    )
    assert steal.status_code == 400 and steal.json()["errors"][0]["code"] == "OTP_INVALID"


# ---------------------------------------------------------------------------------------------- deletion
async def test_deletion_requires_reauthentication(db_app: DbApp) -> None:
    h, _ = await customer(db_app, phone=A)
    assert (await db_app.client.request("DELETE", PROFILE, headers=h, json={})).status_code == 422
    wrong = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": "not-the-password-1"})
    assert wrong.status_code == 401 and wrong.json()["errors"][0]["code"] == "REAUTH_REQUIRED"
    assert (await db_app.client.get(PROFILE, headers=h)).status_code == 200  # still alive


async def test_deletion_with_a_fresh_otp(db_app: DbApp) -> None:
    h, _ = await customer(db_app, phone=A)
    assert (await db_app.client.post(f"{PROFILE}/reauth-otp", headers=h)).status_code == 202
    code = await otp_from_mailbox(db_app.client, A)
    resp = await db_app.client.request("DELETE", PROFILE, headers=h, json={"otp_code": code})
    assert resp.status_code == 200
    assert (await db_app.client.get(PROFILE, headers=h)).status_code == 401


async def test_deletion_consults_the_order_and_wallet_ports(db_app: DbApp, monkeypatch: pytest.MonkeyPatch) -> None:
    h, cid = await customer(db_app, phone=A)
    asked: list[uuid.UUID] = []

    class OpenOrders:
        async def has_open_orders(self, customer_id: uuid.UUID) -> bool:
            asked.append(customer_id)
            return True

    class Wallet:
        async def balance_paise(self, customer_id: uuid.UUID) -> int:
            asked.append(customer_id)
            return 500

    monkeypatch.setattr(ports, "deletion_ports", lambda _session: (OpenOrders(), ports.NoWallet()))
    blocked = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": PASSWORD})
    assert blocked.status_code == 409 and blocked.json()["errors"][0]["code"] == "ACCOUNT_DELETION_BLOCKED"
    monkeypatch.setattr(ports, "deletion_ports", lambda _session: (ports.NoOpenOrders(), Wallet()))
    blocked = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": PASSWORD})
    assert blocked.status_code == 409
    assert asked == [cid, cid]
    assert await db_val(db_app.db, "SELECT deleted_at FROM customers WHERE id = $1", cid) is None


async def _text_columns(db: object) -> list[tuple[str, str]]:
    rows = await db_rows(
        db,  # type: ignore[arg-type]
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'"
        " AND data_type IN ('character varying', 'text', 'jsonb', 'json', 'ARRAY', 'USER-DEFINED')"
        " AND table_name NOT IN ('spatial_ref_sys', 'alembic_version')",
    )
    return [(r["table_name"], r["column_name"]) for r in rows]


async def test_deletion_erases_identity_from_every_table(db_app: DbApp) -> None:
    s = await shop(db_app)
    phone, email, name = "+919800123456", "erase.me.please@example.com", "Zephyrine Quillon"
    tokens = await register_customer(db_app.client, phone=phone, email=email, name=name)
    h = bearer(tokens["access_token"])
    cid = await db_val(db_app.db, "SELECT id FROM customers WHERE phone = $1", phone)
    await db_app.client.post(ADDRESSES, headers=h, json=address_body(line1="Flat 9X, Vermilion Heights"))
    gone = await db_app.client.post(ADDRESSES, headers=h, json=address_body("Old", line1="Plot 3, Saffron Lane"))
    await db_app.client.delete(f"{ADDRESSES}/{gone.json()['data']['id']}", headers=h)  # soft-deleted before
    await db_app.client.post(f"{CART}/items", headers=h, json=item(s.outlet, s.cola, 2))
    resp = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": PASSWORD})
    assert resp.status_code == 200

    needles = [phone, phone[3:], email, name, "Vermilion Heights", "Saffron Lane"]
    hits = []
    for table, column in await _text_columns(db_app.db):
        for needle in needles:
            found = await db_val(
                db_app.db,
                f'SELECT count(*) FROM "{table}" WHERE "{column}"::text ILIKE $1',  # noqa: S608 - schema names
                f"%{needle}%",
            )
            if found:
                hits.append(f"{table}.{column} ~ {needle}")
    assert hits == []  # no row in ANY table still holds the old phone, email, name or address text

    row = (await db_rows(db_app.db, "SELECT * FROM customers WHERE id = $1", cid))[0]
    assert (row["name"], row["phone"], row["email"], row["password_hash"], row["allergens"]) == (
        "Deleted user",
        None,
        None,
        None,
        [],
    )
    assert row["deleted_at"] is not None
    assert await db_val(db_app.db, "SELECT count(*) FROM customer_addresses WHERE customer_id = $1", cid) == 0
    assert await db_val(db_app.db, "SELECT count(*) FROM customer_identity_tombstones WHERE customer_id = $1", cid) == 2
    devices = await db_rows(
        db_app.db, "SELECT ip, user_agent, device_name, revoked_at FROM auth_sessions WHERE subject_id = $1", cid
    )
    assert devices
    assert all(r["revoked_at"] is not None and r["ip"] is None and r["user_agent"] is None for r in devices)


async def test_reregistering_hits_the_tombstone_for_per_user_and_first_order_rules(db_app: DbApp) -> None:
    s = await shop(db_app)
    once = await insert_coupon(db_app.db, "ONCEPP", per_user_limit=1)
    await insert_coupon(db_app.db, "FIRSTONLY", first_order_only=True)
    old_h, old_id = await customer(db_app, phone=A)
    await sql(  # the old account already used ONCEPP
        db_app.db,
        "INSERT INTO coupon_redemptions (id, coupon_id, customer_id, order_ref, idempotency_key, state,"
        " item_discount_paise, delivery_discount_paise, amount_paise, engine_version, rounding_strategy, expires_at,"
        " redeemed_at) VALUES (gen_random_uuid(), $1, $2, 'order-old', 'k-old', 'REDEEMED', 100, 0, 100, 'test',"
        " 'half_up', now(), now())",
        once,
        old_id,
    )
    await insert_order(db_app.db, old_id, s.outlet, status="DELIVERED")  # the OLD account had a (closed) order
    assert (
        await db_app.client.request("DELETE", PROFILE, headers=old_h, json={"password": PASSWORD})
    ).status_code == 200
    new_h, new_id = await customer(db_app, phone=A)  # same phone, brand-new account
    assert new_id != old_id
    assert await db_val(db_app.db, "SELECT linked_customer_ids FROM customers WHERE id = $1", new_id) == [old_id]

    # 5b: the REAL history (orders.ports.OrderHistory) counts the old account's order through the link
    body = {"outlet_id": s.outlet, "items": [{"variant_id": s.cola, "qty": 2}], "codes": ["ONCEPP", "FIRSTONLY"]}
    data = (await db_app.client.post(f"{CUSTOMER}/coupons/validate", headers=new_h, json=body)).json()["data"]
    reasons = {r["code"]: r["reason"] for r in data["rejected"]}
    assert reasons == {"ONCEPP": "PER_USER_LIMIT", "FIRSTONLY": "FIRST_ORDER_ONLY"}
    stranger, _ = await customer(db_app, phone="+919876543299")  # no link, no prior order: FIRSTONLY applies
    first = {**body, "codes": ["FIRSTONLY"]}
    data = (await db_app.client.post(f"{CUSTOMER}/coupons/validate", headers=stranger, json=first)).json()["data"]
    assert data["valid"] is True and data["rejected"] == []


async def test_deletion_tombstones_frees_identifiers_and_removes_carts_and_addresses(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, cid = await customer(db_app, phone=A)
    await db_app.client.post(ADDRESSES, headers=h, json=address_body())
    await db_app.client.post(f"{CART}/items", headers=h, json=item(s.outlet, s.cola, 2))
    resp = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": PASSWORD})
    assert resp.status_code == 200

    settings = make_settings()
    key = settings.OTP_PEPPER_ACTIVE_ID
    stones = await db_rows(db_app.db, "SELECT kind, key_id, identifier_hash FROM customer_identity_tombstones")
    assert [(r["kind"], r["key_id"]) for r in stones] == [("PHONE", key)]
    assert stones[0]["identifier_hash"] == tombstone_hash(settings.otp_peppers()[key], "PHONE", A)
    assert A not in str([dict(r) for r in stones])  # never the plaintext
    assert await db_val(db_app.db, "SELECT count(*) FROM carts WHERE customer_id = $1", cid) == 0
    assert await db_val(db_app.db, "SELECT count(*) FROM customer_addresses") == 0  # HARD-deleted
    assert (await db_app.client.get(PROFILE, headers=h)).status_code == 401  # every token dead
    again = await register_customer(db_app.client, phone=A)  # the phone is free for a new sign-up
    new_id = await db_val(db_app.db, "SELECT id FROM customers WHERE phone = $1 AND deleted_at IS NULL", A)
    assert again["access_token"] and new_id != cid


async def _register_and_delete(app: DbApp, phone: str, email: str) -> object:
    tokens = await register_customer(app.client, phone=phone, email=email)
    cid = await db_val(app.db, "SELECT id FROM customers WHERE phone = $1", phone)
    gone = await app.client.request(
        "DELETE", PROFILE, headers=bearer(tokens["access_token"]), json={"password": PASSWORD}
    )
    assert gone.status_code == 200
    return cid


async def _change_email(app: DbApp, phone: str, email: str) -> httpx.Response:
    h = bearer((await register_customer(app.client, phone=phone))["access_token"])
    await app.client.post(f"{PROFILE}/contact-change", headers=h, json={"channel": "email", "value": email})
    code = await otp_from_mailbox(app.client, email, channel="email")
    return await app.client.post(
        f"{PROFILE}/contact-change/confirm", headers=h, json={"channel": "email", "value": email, "code": code}
    )


async def test_only_verified_identifiers_link_and_the_link_is_silent(db_app: DbApp) -> None:
    # 1. an UNVERIFIED registration email matching a deleted account does not link
    await _register_and_delete(db_app, A, "first.owner@example.com")
    await register_customer(db_app.client, phone=B, email="first.owner@example.com")
    b_id = await db_val(db_app.db, "SELECT id FROM customers WHERE phone = $1", B)
    assert await db_val(db_app.db, "SELECT linked_customer_ids FROM customers WHERE id = $1", b_id) == []

    # 2. an email PROVEN by the contact-change OTP links, and silently: identical answer with or without a link
    old_id = await _register_and_delete(db_app, "+919811110001", "second.owner@example.com")
    with_link = await _change_email(db_app, "+919811110002", "second.owner@example.com")
    no_link = await _change_email(db_app, "+919811110003", "brand.new@example.com")
    assert with_link.status_code == no_link.status_code == 200
    assert with_link.json()["message"] == no_link.json()["message"]
    assert set(with_link.json()["data"]) == set(no_link.json()["data"])  # nothing in the response says "linked"
    linked = await db_val(db_app.db, "SELECT linked_customer_ids FROM customers WHERE phone = '+919811110002'")
    assert linked == [old_id]
    assert await db_val(db_app.db, "SELECT linked_customer_ids FROM customers WHERE phone = '+919811110003'") == []


@pytest.mark.parametrize(("status", "blocked"), [("PENDING", True), ("OUT_FOR_DELIVERY", True), ("DELIVERED", False)])
async def test_a_real_open_order_blocks_deletion(db_app: DbApp, status: str, blocked: bool) -> None:
    """5b: account deletion consults the REAL OrderPort (orders.ports.SqlOrderPort), no substitute."""
    s = await shop(db_app)
    h, cid = await customer(db_app, phone=A)
    await insert_order(db_app.db, cid, s.outlet, status=status)
    resp = await db_app.client.request("DELETE", PROFILE, headers=h, json={"password": PASSWORD})
    if blocked:
        assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "ACCOUNT_DELETION_BLOCKED", resp.text
        assert await db_val(db_app.db, "SELECT deleted_at FROM customers WHERE id = $1", cid) is None
    else:
        assert resp.status_code == 200, resp.text
