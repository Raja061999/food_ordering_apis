"""
Rider COD cash (Phase 9c-1, ADR 0043), end to end over HTTP on a real DB:
  - the door: a COD delivery writes ONE collection (HELD, proof CODE) and captures the order's payment through the
    one capture path (CAPTURED, captured = payable + wallet); a prepaid one writes nothing; a dispatcher's confirmed
    handover records proof DISPATCHER, the dispatcher and the reason;
  - the counter: PARTIAL then SETTLE with a shortfall (tracked, collections DEPOSITED, held-since cleared), an overage
    (flagged, never credited), the stale balance 409 (with the current balance), the reason 422, four eyes, no shift,
    nothing held, another outlet's route / rider (404), the Z-report line + a reconciled close;
  - reversal: only while the drawer is open, once, the collections back HELD; the append-only trigger;
  - the cash limit: a COD offer skips a rider at the limit (a prepaid one still comes), in-flight COD counts, accept
    re-checks under the lock, assign refuses and a manager overrides with a reason (audited);
  - deactivation blocked / overridden, the shift-end warning, the aging job (once per holding), the verifier (finds
    injected drift), my own cash only, statement counts.
"""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest

from app.modules.delivery.cash_jobs import run_cash_aging, verify_rider_cash
from tests.conftest import ADMIN_ORIGIN, DbApp, DbAppFactory, _plain
from tests.integration.auth_helpers import PASSWORD, login_admin, seed_admin
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER, Rider
from tests.integration.kitchen_support import Staff
from tests.integration.rider_cash_support import CashFleet, cash_fleet, cash_invariant, new_key

pytestmark = pytest.mark.db


@pytest.fixture
async def c(make_db_app: DbAppFactory) -> CashFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await cash_fleet(app)


def err(resp: Any) -> str:
    return str(resp.json()["errors"][0]["code"])


def count(resp: Any) -> int:
    return int(resp.headers["X-DB-Query-Count"])


async def collections(app: DbApp, rider_id: str) -> list[dict[str, Any]]:
    rows = await db_rows(
        app.db,
        "SELECT kind, amount_paise, proof, settlement_state, settled_by_id::text AS settled_by, reason_code,"
        " actor_id::text AS actor, order_id::text AS order_id FROM rider_cash_ledger"
        " WHERE rider_id = $1::uuid AND kind = 'COLLECTION' ORDER BY created_at",
        rider_id,
    )
    return [dict(r) for r in rows]


# ================================================================ the door
async def test_a_cod_delivery_collects_once_through_the_one_capture_path_and_prepaid_collects_nothing(
    c: CashFleet,
) -> None:
    r = await c.f.rider(100)
    p, d = await c.delivered(r)
    cod = d["cod_due_paise"]
    assert cod > 0
    [row] = await collections(c.app, r.id)
    assert (row["amount_paise"], row["proof"], row["settlement_state"], row["order_id"]) == (
        cod,
        "CODE",
        "HELD",
        p.order_id,
    )
    assert row["actor"] == str(r.staff.admin_id)
    order = (
        await db_rows(
            c.app.db,
            "SELECT payment_status, captured_paise, payable_paise, wallet_applied_paise FROM orders"
            " WHERE id = $1::uuid",
            p.order_id,
        )
    )[0]
    assert order["payment_status"] == "CAPTURED" and order["payable_paise"] == cod
    assert order["captured_paise"] == order["payable_paise"] + order["wallet_applied_paise"]
    bal = await c.balance(r)
    assert bal["cash_in_hand_paise"] == cod and bal["cash_held_since"] is not None
    mine = await c.my_cash(r)
    assert mine["cash_in_hand_paise"] == cod and mine["today"]["collected_paise"] == cod
    assert mine["today"]["collections"] == 1 and [e["kind"] for e in mine["entries"]] == ["COLLECTION"]
    # a second deliver is refused by the delivery's state (and the UNIQUE would refuse a second collection anyway)
    again = await c.f.act(r, f"/deliveries/{d['id']}/deliver", code="0000")
    assert again.status_code in (409, 422)
    # prepaid: no row, the balance unchanged
    await c.delivered(r, method="ONLINE")
    assert len(await collections(c.app, r.id)) == 1
    assert (await c.balance(r))["cash_in_hand_paise"] == cod
    await cash_invariant(c.app)


async def test_a_dispatcher_confirmed_handover_records_its_proof_actor_and_reason(c: CashFleet) -> None:
    r = await c.f.rider(100)
    p = await c.f.order()
    await c.f.dispatch()
    d = await c.f.accept_next(r)
    await c.f.status(p.order_id, "READY")
    assert (await c.f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
    resp = await c.app.client.post(
        c.url(f"/deliveries/{d['id']}/confirm-delivered"),
        headers=c.f.dispatcher.headers,
        json={"reason": "CUSTOMER_CANNOT_SEE_CODE", "note": "app crashed, customer confirmed by phone"},
    )
    assert resp.status_code == 200, resp.text
    [row] = await collections(c.app, r.id)
    assert (row["proof"], row["reason_code"], row["actor"]) == (
        "DISPATCHER",
        "CUSTOMER_CANNOT_SEE_CODE",
        str(c.f.dispatcher.admin_id),
    )
    assert (await c.balance(r))["cash_in_hand_paise"] == d["cod_due_paise"]  # the rider holds it, not the dispatcher
    missing = await c.app.client.post(
        c.url(f"/deliveries/{d['id']}/confirm-delivered"), headers=c.f.dispatcher.headers, json={"note": "no reason"}
    )
    assert missing.status_code == 422


# ================================================================ the counter
async def test_partial_then_settle_short_tracks_the_shortfall_and_settles_the_collections(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d1 = await c.delivered(r)
    _, d2 = await c.delivered(r)
    held = d1["cod_due_paise"] + d2["cod_due_paise"]
    shift = await c.open_shift(c.cashier)
    part = await c.deposit(c.cashier, r, 10_000, held, "PARTIAL")
    assert part.status_code == 200, part.text
    assert part.json()["data"]["cash_in_hand_paise"] == held - 10_000 and part.json()["data"]["variance_paise"] == 0
    assert {x["settlement_state"] for x in await collections(c.app, r.id)} == {"HELD"}  # a partial settles nothing
    bad = await c.deposit(c.cashier, r, held, held - 10_000, "PARTIAL")  # PARTIAL must be less than the balance
    assert bad.status_code == 422
    left = held - 10_000
    no_reason = await c.deposit(c.cashier, r, left - 500, left)
    assert no_reason.status_code == 422 and err(no_reason) == "RIDER_CASH_VARIANCE_REASON_REQUIRED"
    settle = await c.deposit(c.cashier, r, left - 500, left, reason="CHANGE_GIVEN")
    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    assert (data["variance_paise"], data["cash_in_hand_paise"], data["shortfall_open_paise"]) == (-500, 0, 500)
    assert data["needs_review"] is False  # 500 paise is under the review threshold
    bal = await c.balance(r)
    assert bal["cash_held_since"] is None and bal["shortfall_open_paise"] == 500
    cols = await collections(c.app, r.id)
    assert {x["settlement_state"] for x in cols} == {"DEPOSITED"} and {x["settled_by"] for x in cols} == {
        data["deposit_id"]
    }
    events = await db_rows(
        c.app.db,
        "SELECT event_type, aggregate_type, aggregate_version, payload FROM outbox_events"
        " WHERE aggregate_id = $1 ORDER BY seq",
        r.id,
    )
    assert [e["event_type"] for e in events] == ["RiderCashDeposited", "RiderCashDeposited", "RiderCashVariance"]
    assert {e["aggregate_type"] for e in events} == {"rider"}
    assert (
        events[1]["aggregate_version"] < events[2]["aggregate_version"]
        or events[1]["aggregate_version"] == (events[2]["aggregate_version"])
    )
    # the X-report: the rider cash is its own drawer line, in the expected cash, not in sales
    report = await c.app.client.get(c.url(f"/pos/shifts/{shift['id']}/report"), headers=c.cashier.headers)
    drawer = report.json()["data"]["drawer"]
    assert drawer["rider_cash_paise"] == drawer["rider_cash_deposits_paise"] == held - 500
    assert drawer["expected_cash_paise"] == 100_000 + held - 500
    assert report.json()["data"]["collected_paise"] == 0 and report.json()["data"]["sales"]["grand_total_paise"] == 0
    closed = await c.app.client.post(
        c.url(f"/pos/shifts/{shift['id']}/close"),
        headers=c.cashier.headers,
        json={"counted_cash_paise": drawer["expected_cash_paise"]},
    )
    assert closed.status_code == 200 and closed.json()["data"]["variance_paise"] == 0, closed.text
    z = (await c.app.client.get(c.url(f"/pos/shifts/{shift['id']}/report"), headers=c.cashier.headers)).json()
    assert z["data"]["kind"] == "Z" and z["data"]["drawer"]["rider_cash_deposits_paise"] == held - 500
    await cash_invariant(c.app)


async def test_an_overage_is_flagged_never_credited_and_a_stale_balance_is_409_with_the_current_one(
    c: CashFleet,
) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    held = d["cod_due_paise"]
    await c.open_shift(c.cashier)
    stale = await c.deposit(c.cashier, r, held, held - 1)
    assert stale.status_code == 409 and err(stale) == "RIDER_CASH_BALANCE_CHANGED"
    assert stale.json()["data"] == {"cash_in_hand_paise": held}
    over = await c.deposit(c.cashier, r, held + 2_000, held, reason="CASH_FOUND")
    assert over.status_code == 200, over.text
    assert over.json()["data"]["needs_review"] is True and over.json()["data"]["variance_paise"] == 2_000
    bal = await c.balance(r)
    assert (bal["cash_in_hand_paise"], bal["shortfall_open_paise"]) == (0, 0)  # no credit, no shortfall
    flagged = await db_val(c.app.db, "SELECT count(*) FROM rider_cash_ledger WHERE kind = 'VARIANCE' AND needs_review")
    assert flagged == 1
    nothing = await c.deposit(c.cashier, r, 100, 0)
    assert nothing.status_code == 409 and err(nothing) == "RIDER_CASH_NOTHING_HELD"
    await cash_invariant(c.app)


async def test_the_cashiers_shift_and_another_outlets_rider_or_route(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    held = d["cod_due_paise"]
    no_shift = await c.deposit(c.cashier, r, held, held)
    assert no_shift.status_code == 409 and err(no_shift) == "POS_SHIFT_REQUIRED"
    elsewhere = str(uuid.uuid4())
    # this outlet's cashier on another outlet's route: no permission there (403)
    other = await c.deposit(c.cashier, r, held, held, outlet=elsewhere)
    assert other.status_code == 403
    # head office on another outlet's route: the rider is not that outlet's -> not found (404), reads too
    assert (await c.deposit(Staff(c.f.shop.root, uuid.uuid4()), r, held, held, outlet=elsewhere)).status_code == 404
    entries = await c.app.client.get(
        f"/api/v1/admin/outlets/{elsewhere}/riders/{r.id}/cash/entries", headers=c.f.shop.root
    )
    assert entries.status_code == 404
    # an unknown rider id at this outlet: 404 too (IDOR)
    ghost = Rider(r.staff, str(uuid.uuid4()))
    await c.open_shift(c.cashier)
    assert (await c.deposit(c.cashier, ghost, held, held)).status_code == 404
    assert (await c.deposit(c.cashier, r, held, held)).status_code == 200
    await cash_invariant(c.app)


async def test_the_own_cash_rule_for_the_cashier_rider(c: CashFleet) -> None:
    email = f"both-{uuid.uuid4().hex[:8]}@example.com"
    both_id = await seed_admin(
        c.app.db, email, roles=[("RIDER", uuid.UUID(c.f.outlet)), ("CASHIER", uuid.UUID(c.f.outlet))]
    )
    tokens = await login_admin(c.app.client, email, PASSWORD)
    both = Staff({"Authorization": f"Bearer {tokens['access_token']}", "Origin": ADMIN_ORIGIN}, both_id)
    made = await c.app.client.post(
        c.url("/riders"),
        headers=c.f.dispatcher.headers,
        json={"admin_user_id": str(both_id), "home_outlet_id": c.f.outlet},
    )
    me = Rider(both, made.json()["data"]["id"])
    await c.app.client.put(c.url(f"/riders/{me.id}/kyc"), headers=c.f.dispatcher.headers, json={"status": "VERIFIED"})
    assert (await c.app.client.post(f"{RIDER}/shift/start", headers=me.headers)).status_code == 201
    await c.f.move(me, 100)
    _, d = await c.delivered(me)
    await c.open_shift(both)
    own = await c.deposit(both, me, d["cod_due_paise"], d["cod_due_paise"])
    assert own.status_code == 403 and err(own) == "RIDER_CASH_SELF_DEPOSIT"
    await c.open_shift(c.cashier)
    assert (await c.deposit(c.cashier, me, d["cod_due_paise"], d["cod_due_paise"])).status_code == 200


# ================================================================ reversal + the ledger's guard
async def test_a_reversal_is_once_only_while_the_drawer_is_open_and_puts_the_collections_back(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    held = d["cod_due_paise"]
    shift = await c.open_shift(c.cashier)
    settle = (await c.deposit(c.cashier, r, held - 300, held, reason="COUNTING_ERROR")).json()["data"]
    coll = (await collections(c.app, r.id))[0]
    collection_id = await db_val(c.app.db, "SELECT id::text FROM rider_cash_ledger WHERE kind = 'COLLECTION'")
    assert (await c.reverse(c.manager, collection_id)).status_code == 409  # a collection follows its delivery
    assert (await c.reverse(c.manager, settle["variance_id"])).status_code == 409  # reverse the DEPOSIT instead
    assert (await c.reverse(c.cashier, settle["deposit_id"])).status_code == 403  # rider_cash:reverse
    rev = await c.reverse(c.manager, settle["deposit_id"])
    assert rev.status_code == 200, rev.text
    assert sorted(e["amount_paise"] for e in rev.json()["data"]) == sorted([held - 300, 300])
    bal = await c.balance(r)
    assert (bal["cash_in_hand_paise"], bal["shortfall_open_paise"]) == (held, 0) and bal["cash_held_since"] is not None
    assert {x["settlement_state"] for x in await collections(c.app, r.id)} == {"HELD"} and coll["settled_by"]
    again = await c.reverse(c.manager, settle["deposit_id"])
    assert again.status_code == 409 and err(again) == "RIDER_CASH_NOT_REVERSIBLE"
    movements = await db_rows(
        c.app.db,
        "SELECT kind, amount_paise FROM pos_cash_movements WHERE shift_id = $1::uuid ORDER BY created_at",
        shift["id"],
    )
    assert [(m["kind"], m["amount_paise"]) for m in movements] == [
        ("RIDER_CASH_DEPOSIT", held - 300),
        ("RIDER_CASH_REVERSAL", held - 300),
    ]
    # a deposit into a drawer that has since CLOSED: an adjustment for 9c-2, not a reversal
    second = (await c.deposit(c.cashier, r, held, held)).json()["data"]
    report = (await c.app.client.get(c.url(f"/pos/shifts/{shift['id']}/report"), headers=c.cashier.headers)).json()
    closed = await c.app.client.post(
        c.url(f"/pos/shifts/{shift['id']}/close"),
        headers=c.cashier.headers,
        json={"counted_cash_paise": report["data"]["drawer"]["expected_cash_paise"]},
    )
    assert closed.status_code == 200, closed.text
    late = await c.reverse(c.manager, second["deposit_id"])
    assert late.status_code == 409 and err(late) == "RIDER_CASH_NOT_REVERSIBLE"
    await cash_invariant(c.app)


async def test_the_ledger_is_append_only_for_the_app_role(c: CashFleet) -> None:
    r = await c.f.rider(100)
    await c.delivered(r)
    conn = await asyncpg.connect(_plain(c.app.db.app_url))
    try:
        entry = await conn.fetchval("SELECT id FROM rider_cash_ledger LIMIT 1")
        for sql in (
            "UPDATE rider_cash_ledger SET amount_paise = amount_paise + 1",
            "UPDATE rider_cash_ledger SET kind = 'DEPOSIT'",
            "DELETE FROM rider_cash_ledger",
            "TRUNCATE rider_cash_ledger CASCADE",
        ):
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(sql)
        # the two narrow exceptions: erasure of the note, and nothing else changed
        await conn.execute("UPDATE rider_cash_ledger SET note = NULL WHERE id = $1", entry)
        with pytest.raises(asyncpg.PostgresError):  # a note may be blanked, never rewritten
            await conn.execute("UPDATE rider_cash_ledger SET note = 'rewritten' WHERE id = $1", entry)
    finally:
        await conn.close()


# ================================================================ the cash limit
async def test_a_cod_offer_skips_a_rider_at_the_limit_while_a_prepaid_one_still_comes(c: CashFleet) -> None:
    near = await c.f.rider(100)
    _, d = await c.delivered(near)
    cod = d["cod_due_paise"]
    far = await c.f.rider(1500, bearing=90)
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = 2 * cod  # near: cod held + cod new = 2 cod -> blocked
    cod_order = await c.f.order()
    await c.f.dispatch()
    assert await c.f.offer_of(near) is None
    offered = await c.f.offer_of(far)
    assert offered is not None and offered["delivery_id"] == (await c.f.delivery_of(cod_order.order_id))["id"]
    paid = await c.f.order(method="ONLINE")
    await c.f.dispatch()
    prepaid = await c.f.offer_of(near)
    assert prepaid is not None and prepaid["delivery_id"] == (await c.f.delivery_of(paid.order_id))["id"]
    assert (await c.f.act(near, f"/offers/{prepaid['id']}/accept")).status_code == 200


async def test_in_flight_cod_counts_and_accept_rechecks_under_the_lock(c: CashFleet) -> None:
    r = await c.f.rider(100, max_active=3)
    first = await c.f.order()
    await c.f.dispatch()
    d1 = await c.f.accept_next(r)  # in flight: accepted, not delivered (cash 0)
    cod = d1["cod_due_paise"]
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = 2 * cod  # in flight cod + new cod = 2 cod -> blocked
    await c.f.order()
    await c.f.dispatch()
    assert await c.f.offer_of(r) is None  # in-flight COD counted at the offer
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = 3 * cod
    await c.f.dispatch()
    offer = await c.f.offer_of(r)
    assert offer is not None
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = 2 * cod  # the limit drops while the offer is pending
    refused = await c.f.act(r, f"/offers/{offer['id']}/accept")
    assert refused.status_code == 409 and err(refused) == "RIDER_CASH_LIMIT"
    assert refused.json()["data"]["exposure_paise"] == 2 * cod and first.order_id


async def test_assign_respects_the_limit_and_an_override_needs_a_reason_and_is_audited(c: CashFleet) -> None:
    r = await c.f.rider(100, max_active=3)
    _, d = await c.delivered(r)
    cod = d["cod_due_paise"]
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = 2 * cod
    c.app.container.settings.DELIVERY_ASSIGN_STRATEGY = "MANUAL"
    p = await c.f.order()
    target = await c.f.delivery_of(p.order_id)
    path = c.url(f"/deliveries/{target['id']}/assign")
    refused = await c.app.client.post(path, headers=c.f.dispatcher.headers, json={"rider_id": r.id})
    assert refused.status_code == 409 and err(refused) == "RIDER_CASH_LIMIT"
    by_cashier = await c.app.client.post(
        path, headers=c.cashier.headers, json={"rider_id": r.id, "cash_limit_override_reason": "busy evening"}
    )
    assert by_cashier.status_code == 403
    over = await c.app.client.post(
        path, headers=c.manager.headers, json={"rider_id": r.id, "cash_limit_override_reason": "only rider in range"}
    )
    assert over.status_code == 200, over.text
    assert over.json()["data"]["params"]["cash_limit_override_reason"] == "only rider in range"
    audited = await db_val(
        c.app.db,
        "SELECT count(*) FROM audit_logs WHERE action = 'delivery.command' AND entity_id = $1",
        target["id"],
    )
    assert audited == 1


# ================================================================ lifecycle: shift end, deactivation, aging, verify
async def test_ending_a_shift_with_cash_warns_and_deactivation_needs_an_override(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    ended = await c.app.client.post(f"{RIDER}/shift/end", headers=r.headers)
    assert ended.status_code == 200, ended.text
    assert ended.json()["data"]["cash_in_hand_paise"] == d["cod_due_paise"] and ended.json()["data"]["warning"]
    admin = c.f.shop.root  # SUPER_ADMIN: has rider_cash:override
    path = f"/api/v1/admin/users/{r.staff.admin_id}/deactivate"
    blocked = await c.app.client.post(path, headers=admin)
    assert blocked.status_code == 409 and err(blocked) == "RIDER_HOLDS_CASH"
    assert blocked.json()["data"]["cash_in_hand_paise"] == d["cod_due_paise"]
    over = await c.app.client.post(path, headers=admin, json={"cash_override_reason": "left the city, cash recovered"})
    assert over.status_code == 200, over.text
    assert (
        await db_val(c.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'rider_cash.override_deactivation'") == 1
    )
    assert (await c.balance(r))["cash_in_hand_paise"] == d["cod_due_paise"]  # kept, to be settled (9c-2)


async def test_held_since_follows_the_balance_and_the_aging_job_alerts_once_per_holding(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    settings = c.app.container.settings
    factory = c.app.container.session_factory
    first = await run_cash_aging(factory, settings)
    assert first.flagged == 0 and first.holding == 1  # not old enough yet
    conn = await asyncpg.connect(_plain(c.app.db.admin_url))
    try:  # 30 h ago (a test shortcut on the rider row: the ledger is untouched)
        await conn.execute("UPDATE riders SET cash_held_since = now() - interval '30 hours' WHERE id = $1::uuid", r.id)
    finally:
        await conn.close()
    flagged = await run_cash_aging(factory, settings)
    assert (flagged.flagged, flagged.events, flagged.too_long) == (1, 1, 1)
    assert (await run_cash_aging(factory, settings)).flagged == 0  # once per holding
    alert = await db_rows(c.app.db, "SELECT payload FROM outbox_events WHERE event_type = 'RiderCashHeldTooLong'")
    assert len(alert) == 1
    await c.open_shift(c.cashier)
    assert (await c.deposit(c.cashier, r, d["cod_due_paise"], d["cod_due_paise"])).status_code == 200
    bal = await c.balance(r)
    assert bal["cash_held_since"] is None and bal["cash_hold_alerted_at"] is None  # cleared at 0
    await c.delivered(r)
    assert (await c.balance(r))["cash_held_since"] is not None  # a new holding starts the clock again


async def test_the_verifier_is_clean_then_finds_injected_drift(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    await c.open_shift(c.cashier)
    await c.deposit(c.cashier, r, 1_000, d["cod_due_paise"], "PARTIAL")
    settings = c.app.container.settings
    async with c.app.container.session_factory() as session, session.begin():
        assert await verify_rider_cash(session, settings) == []
    conn = await asyncpg.connect(_plain(c.app.db.admin_url))
    try:
        await conn.execute("UPDATE riders SET cash_in_hand_paise = cash_in_hand_paise + 7 WHERE id = $1::uuid", r.id)
    finally:
        await conn.close()
    async with c.app.container.session_factory() as session, session.begin():
        problems = await verify_rider_cash(session, settings)
    assert [p.check for p in problems] == ["balance"] and r.id in problems[0].ref


async def test_reads_are_scoped_my_cash_has_no_id_and_the_outlet_list_pages_with_separate_totals(c: CashFleet) -> None:
    riders = []
    for i in range(3):  # one at a time: each is the only rider on duty for its delivery, then goes off duty
        r = await c.f.rider(100 + i * 10)
        await c.delivered(r)
        assert (await c.app.client.post(f"{RIDER}/shift/end", headers=r.headers)).status_code == 200
        riders.append(r)
    page1 = await c.app.client.get(c.url("/rider-cash?limit=2"), headers=c.cashier.headers)
    assert page1.status_code == 200, page1.text
    body = page1.json()["data"]
    assert len(body["riders"]) == 2 and body["totals"]["riders_holding"] == 3 and body["next_cursor"]
    page2 = await c.app.client.get(c.url(f"/rider-cash?limit=2&after={body['next_cursor']}"), headers=c.cashier.headers)
    ids = [x["rider_id"] for x in body["riders"] + page2.json()["data"]["riders"]]
    assert sorted(ids) == sorted(r.id for r in riders) and page2.json()["data"]["next_cursor"] is None
    as_rider = await c.app.client.get(c.url("/rider-cash"), headers=riders[0].headers)
    assert as_rider.status_code == 403  # the RIDER role reads only its own cash (GET /rider/cash)
    shifts = await c.app.client.get(c.url(f"/riders/{riders[0].id}/cash/shifts"), headers=c.cashier.headers)
    assert shifts.status_code == 200 and shifts.json()["data"][0]["collections"] == 1


# ================================================================ statement counts
async def test_statement_counts_deliver_prepaid_unchanged_cod_plus_one_and_the_deposit(c: CashFleet) -> None:
    r = await c.f.rider(100)
    seen: dict[str, int] = {}
    for method in ("ONLINE", "COD"):
        p = await c.f.order(method=method)
        await c.f.dispatch()
        offer = await c.f.offer_of(r)
        assert offer is not None
        accepted = await c.f.act(r, f"/offers/{offer['id']}/accept")
        seen[f"accept_{method}"] = count(accepted)
        d = accepted.json()["data"]
        await c.f.status(p.order_id, "READY")
        await c.f.act(r, f"/deliveries/{d['id']}/pickup")
        code = await c.f.customer_code(p)
        seen[f"deliver_{method}"] = count(await c.f.act(r, f"/deliveries/{d['id']}/deliver", code=code))
    bal = (await c.balance(r))["cash_in_hand_paise"]
    await c.open_shift(c.cashier)
    seen["deposit_partial"] = count(await c.deposit(c.cashier, r, 100, bal, "PARTIAL"))
    seen["deposit_settle_short"] = count(await c.deposit(c.cashier, r, bal - 200, bal - 100, reason="CASH_LOST"))
    replay_key = new_key()
    _, d2 = await c.delivered(r)
    first = await c.deposit(c.cashier, r, d2["cod_due_paise"], d2["cod_due_paise"], key=replay_key)
    seen["deposit_settle"] = count(first)
    seen["deposit_replay"] = count(
        await c.deposit(c.cashier, r, d2["cod_due_paise"], d2["cod_due_paise"], key=replay_key)
    )
    seen["my_cash"] = count(await c.app.client.get(f"{RIDER}/cash", headers=r.headers))
    seen["outlet_list"] = count(await c.app.client.get(c.url("/rider-cash"), headers=c.cashier.headers))
    print("STATEMENTS", seen)  # noqa: T201 - the numbers go into PROGRESS / PERFORMANCE
    assert seen == PINNED, seen


# Measured, then pinned. Every count includes the request's session / permission check.
#   accept: 12 prepaid (9a, unchanged), 13 COD (+ the in-flight COD sum under the rider lock);
#   deliver: 14 prepaid (9a, unchanged), 15 COD (+ the COLLECTION INSERT; the capture rides the order UPDATE, the cash
#            the rider UPDATE);
#   deposit SETTLE 13: session check; LOCK rider; the key lookup (under the lock); audit "before" snapshot; the POS
#            shift FOR SHARE; ledger INSERT (DEPOSIT); the HELD collections -> DEPOSITED (one UPDATE); rider UPDATE;
#            drawer INSERT; key INSERT; audit "after" snapshot; outbox INSERT; audit INSERT;
#   deposit PARTIAL 12: the same without the settle UPDATE; SETTLE with a variance 14: + the second outbox row
#            (RiderCashVariance; the VARIANCE row rides the same ledger INSERT);
#   a replay of a key: 3 (session check, LOCK rider, the key lookup -> the stored answer, rolled back: no audit);
#   my_cash 4: session check, my profile, today's sums, my newest entries; outlet_list 3: session check, the page,
#            the totals (a separate aggregate).
PINNED: dict[str, int] = {
    "accept_ONLINE": 12,
    "deliver_ONLINE": 14,
    "accept_COD": 13,
    "deliver_COD": 15,
    "deposit_partial": 12,
    "deposit_settle_short": 14,
    "deposit_settle": 13,
    "deposit_replay": 3,
    "my_cash": 4,
    "outlet_list": 3,
}
