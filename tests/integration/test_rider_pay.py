"""
Rider pay (Phase 9c-2a, ADR 0044), end to end over HTTP on a real DB, with the REAL rider-earnings consumer:
  - earnings: a delivered order pays base + road km beyond the included distance, priced from the DELIVERY's stored
    facts (measured once at the finish) by the card in force at its finished_at, once (a replayed / duplicated event
    pays nothing more); every input is in the breakdown; a later card never changes a past earning;
  - no card: nothing in the ledger, the delivery waits in rider_earnings_pending; a back-dated FIRST card prices it
    at once; the sweep prices what a card covers (idempotent);
  - a failed delivery pays the failed-attempt pay only with a proven attempt at the door (a door reason + a fresh fix
    near the drop-off); far away or a non-door reason pays 0;
  - rate cards: back-dated only before the outlet's earliest card (422 otherwise), never two at one instant (409);
    GET /rider/earnings (own only) and the manager's view;
  - the variance review: the queue, four eyes, DEDUCT above the cap deducts the cap and CARRIES the rest (capped),
    a cap of 0 -> 409, stale open amount (409), then WAIVE closes it, an overage CONFIRMed once, a resolved variance
    can no longer be reversed;
  - adjustments: maker-checker, CASH after the shift closed, a CASH correction to 0 settles the HELD collections,
    EARNINGS never below 0, stale version, decided once (a new key -> 409; the same key replays), Idempotency-Key
    replay / reuse on request and approve, expiry, the large-amount permission;
  - the verifier (clean, then finds injected drift; a delivery neither paid nor pending after the lag).
Statement counts are upper bounds until the first real run pins them (ADR 0044: TBD).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.common.static_data.rider_pay import EarningOutcome
from app.core.uow import UnitOfWork
from app.modules.delivery.cash_jobs import verify_rider_cash
from app.modules.delivery.earnings import DistanceRateCard, RateTerms
from app.modules.delivery.pay_jobs import sweep_pending, verify_rider_earnings
from app.modules.delivery.settlement import expire_adjustments
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER, Rider
from tests.integration.order_change_support import Placed
from tests.integration.rider_pay_support import (
    CARD,
    PayFleet,
    consume_delivery_events,
    delivery_events,
    new_key,
    pay_fleet,
    pay_invariant,
    record_of,
)

pytestmark = pytest.mark.db
TERMS = RateTerms(**CARD, road_factor_bp=13500)


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


def err(resp: Any) -> str:
    return str(resp.json()["errors"][0]["code"])


def count(resp: Any) -> int:
    return int(resp.headers["X-DB-Query-Count"])


async def earnings_rows(app: DbApp, rider_id: str) -> list[dict[str, Any]]:
    rows = await db_rows(
        app.db,
        "SELECT kind, amount_paise, delivery_id::text AS delivery_id, rate_card_id::text AS card, straight_m,"
        " breakdown, cash_entry_id::text AS cash_entry, adjustment_id::text AS adjustment"
        " FROM rider_earnings_ledger WHERE rider_id = $1::uuid ORDER BY created_at, id",
        rider_id,
    )
    return [
        {**r, "breakdown": r["breakdown"] and json.loads(r["breakdown"])} for r in map(dict, rows)
    ]  # asyncpg: jsonb as text


async def facts_of(app: DbApp, delivery_id: str) -> dict[str, Any]:
    [row] = await db_rows(
        app.db,
        "SELECT straight_m, attempt_m, attempt_proven, finished_at FROM deliveries WHERE id = $1::uuid",
        delivery_id,
    )
    return dict(row)


async def stored_geodesic_m(app: DbApp, delivery_id: str) -> float:
    """The outlet -> drop-off distance on the WGS84 spheroid, computed here from the stored points (unrounded)."""
    value = await db_val(
        app.db,
        "SELECT ST_Distance(ol.location, o.delivery_location) FROM deliveries d JOIN orders o ON o.id = d.order_id"
        " JOIN outlets ol ON ol.id = d.outlet_id WHERE d.id = $1::uuid",
        delivery_id,
    )
    return float(value)


async def pending_ids(app: DbApp) -> list[str]:
    rows = await db_rows(app.db, "SELECT delivery_id::text AS d FROM rider_earnings_pending ORDER BY finished_at")
    return [r["d"] for r in rows]


async def picked_up(p: PayFleet, r: Rider, metres: float = 0) -> tuple[Placed, dict[str, Any]]:
    """A COD order whose drop-off is `metres` from the outlet, accepted and picked up by `r`."""
    placed = await p.c.f.order()
    await p.drop_off_at(placed, metres)
    await p.c.f.dispatch()
    d = await p.c.f.accept_next(r)
    await p.c.f.status(placed.order_id, "READY")
    assert (await p.c.f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
    return placed, d


async def delivered_far(p: PayFleet, r: Rider, metres: float, *, consume: bool = True) -> dict[str, Any]:
    """A COD order whose drop-off is `metres` from the outlet, delivered by `r`, priced by the consumer."""
    placed, d = await picked_up(p, r, metres)
    done = await p.c.f.act(r, f"/deliveries/{d['id']}/deliver", code=await p.c.f.customer_code(placed))
    assert done.status_code == 200, done.text
    if consume:
        await consume_delivery_events(p.app)
    data: dict[str, Any] = done.json()["data"]
    return data


async def failed(
    p: PayFleet, r: Rider, reason: str, *, at_door: bool, stale_fix: bool = False, metres: float = 3000
) -> dict[str, Any]:
    """A delivery `metres` out, failed by `r` with `reason`: at the door (a fresh fix 40 m from the drop-off) or not."""
    assert (await p.c.f.move(r, 100)).status_code == 200  # back near the outlet for the next offer
    placed, d = await picked_up(p, r, metres)
    if at_door:
        await p.at_door(r, placed, metres_off=40)  # inside DELIVERY_ATTEMPT_RADIUS_M
    if stale_fix:
        await db_rows(
            p.app.db, "UPDATE rider_positions SET updated_at = now() - interval '1 hour' WHERE rider_id = $1", r.id
        )
    resp = await p.c.f.act(r, f"/deliveries/{d['id']}/fail", reason=reason)
    assert resp.status_code == 200, resp.text
    await consume_delivery_events(p.app)
    return d


# ================================================================ earnings
async def test_a_delivery_is_paid_once_by_the_card_in_force_from_its_stored_facts(p: PayFleet) -> None:
    resp = await p.card()
    assert resp.status_code == 201, resp.text
    card = resp.json()["data"]
    assert card["road_factor_bp"] == 13500  # the ETA's road factor by default
    r = await p.c.f.rider(100)
    d = await delivered_far(p, r, 4000)
    facts = await facts_of(p.app, d["id"])
    # measured once, at the finish: PostGIS's geodesic between the STORED outlet and drop-off, to the metre
    assert abs(facts["straight_m"] - await stored_geodesic_m(p.app, d["id"])) <= 1
    # and the helper put the drop-off where we meant: its flat-earth degree (111,320 m) is ~0.6 % long at 13 N
    assert abs(facts["straight_m"] - 4000) <= 40
    assert facts["attempt_m"] is None and facts["attempt_proven"] is None  # proof is a FAILED delivery's only
    [row] = await earnings_rows(p.app, r.id)
    expected = DistanceRateCard().price(TERMS, EarningOutcome.DELIVERED, facts["straight_m"])
    assert (row["kind"], row["delivery_id"], row["card"], row["amount_paise"], row["straight_m"]) == (
        "EARNING",
        d["id"],
        card["id"],
        expected.amount_paise,
        facts["straight_m"],
    )
    assert expected.amount_paise > CARD["base_paise"]  # the distance part is paid
    b = row["breakdown"]
    assert b["rule"] == "DISTANCE_RATE_CARD" and b["road_m"] > 5000
    assert {k: b[k] for k in ("base_paise", "per_km_paise", "included_m", "road_factor_bp")} == {
        "base_paise": CARD["base_paise"],
        "per_km_paise": CARD["per_km_paise"],
        "included_m": CARD["included_m"],
        "road_factor_bp": 13500,
    }  # every input: recomputable without the card
    # a duplicate of the same event (redelivery) and a second, different event for the same delivery pay nothing
    [event] = await delivery_events(p.app, "DeliveryDelivered")
    from app.messaging.outbox_publisher import to_envelope  # noqa: PLC0415
    from app.modules.delivery.earnings_consumer import RiderEarningsConsumer  # noqa: PLC0415
    from tests.integration.payment_support import NoPublisher  # noqa: PLC0415

    consumer = RiderEarningsConsumer(
        p.app.container.settings, NoPublisher(), session_factory=p.app.container.session_factory
    )
    env = to_envelope(event, "test")
    await consumer.consume(env, record_of(event))
    await consumer.consume(env.model_copy(update={"event_id": uuid.uuid4()}), record_of(event))
    assert len(await earnings_rows(p.app, r.id)) == 1
    mine = await p.earnings(r)
    assert mine["earnings_balance_paise"] == expected.amount_paise == mine["period"]["earned_paise"]
    assert mine["today"] == {"earned_paise": expected.amount_paise, "deliveries": 1} == mine["week"]
    assert mine["entries"][0]["breakdown"]["distance_paise"] == expected.breakdown["distance_paise"]
    recorded = await delivery_events(p.app, "RiderEarningRecorded")
    assert len(recorded) == 1 and recorded[0].aggregate_type == "rider"
    assert recorded[0].payload["rate_card_id"] == card["id"]
    assert "drop_off" not in str(recorded[0].payload) and "lat" not in recorded[0].payload  # ids + amounts only
    await pay_invariant(p.app)


async def test_a_new_card_never_changes_a_past_earning(p: PayFleet) -> None:
    old = (await p.card()).json()["data"]
    r = await p.c.f.rider(100)
    first = await delivered_far(p, r, 3000)
    [before] = await earnings_rows(p.app, r.id)
    new = await p.card(base_paise=9_000, per_km_paise=2_000)
    assert new.status_code == 201, new.text
    # the outlet moves and the order's address is edited: the stored facts and the earning stay
    await db_rows(
        p.app.db,
        "UPDATE outlets SET location = ST_Project(location, 5000, 0) WHERE id = $1::uuid",
        p.c.f.outlet,
    )
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []  # still the card in force then
    second = await delivered_far(p, r, 3000)
    rows = await earnings_rows(p.app, r.id)
    assert rows[0] == before and rows[0]["card"] == old["id"]  # unchanged
    assert rows[1]["card"] == new.json()["data"]["id"] and rows[1]["delivery_id"] == second["id"]
    assert rows[1]["amount_paise"] > rows[0]["amount_paise"]
    assert (await facts_of(p.app, first["id"]))["straight_m"] == before["straight_m"]
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def test_a_delivery_with_no_card_waits_and_a_backdated_first_card_prices_it(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    d = await delivered_far(p, r, 1000)  # no card at all yet
    assert await earnings_rows(p.app, r.id) == []  # nothing in the append-only ledger
    assert await pending_ids(p.app) == [d["id"]]
    assert (await p.earnings(r))["earnings_balance_paise"] == 0
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []  # waiting is not drift
    now = await p.card()  # starts NOW: it does not cover a delivery that finished before it
    assert now.status_code == 201 and now.json()["data"]["priced_pending"] == 0
    assert await pending_ids(p.app) == [d["id"]]
    first = await p.card(base_paise=4_000, effective_from="2020-01-01T00:00:00Z")  # before the earliest card
    assert first.status_code == 201, first.text
    assert first.json()["data"]["priced_pending"] == 1
    assert await pending_ids(p.app) == []
    [row] = await earnings_rows(p.app, r.id)
    assert (row["delivery_id"], row["card"], row["amount_paise"]) == (d["id"], first.json()["data"]["id"], 4_000)
    assert (await p.earnings(r))["earnings_balance_paise"] == 4_000
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def test_the_pending_sweep_prices_what_a_card_covers_and_is_idempotent(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    d = await delivered_far(p, r, 0)
    assert await pending_ids(p.app) == [d["id"]]
    factory, settings = p.app.container.session_factory, p.app.container.settings
    nothing = await sweep_pending(factory, settings)  # no card covers it: it keeps waiting
    assert (nothing.priced, nothing.waiting) == (0, 1)
    # a card that covers it, as if a publish had priced only its first PENDING_BATCH_MAX deliveries
    await db_rows(
        p.app.db,
        "INSERT INTO rider_rate_cards (id, outlet_id, effective_from, base_paise, per_km_paise, included_m,"
        " failed_attempt_paise, road_factor_bp, created_by) SELECT gen_random_uuid(), $1::uuid,"
        " '2020-01-01', 3000, 800, 2000, 1500, 13500, $2::uuid",
        p.c.f.outlet,
        p.c.manager.admin_id,
    )
    run = await sweep_pending(factory, settings)
    assert (run.outlets, run.priced, run.waiting, run.oldest_s) == (1, 1, 0, 0)
    again = await sweep_pending(factory, settings)
    assert (again.priced, again.waiting) == (0, 0)
    assert [x["delivery_id"] for x in await earnings_rows(p.app, r.id)] == [d["id"]]
    await pay_invariant(p.app)


async def test_a_failed_delivery_pays_the_failed_attempt_only_with_proof_of_an_attempt_at_the_door(
    p: PayFleet,
) -> None:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100, max_active=1)
    door = await failed(p, r, "CUSTOMER_UNREACHABLE", at_door=True)
    facts = await facts_of(p.app, door["id"])
    assert facts["attempt_proven"] is True and facts["attempt_m"] <= 60
    away = await failed(p, r, "CUSTOMER_UNREACHABLE", at_door=False)  # the rider's fix: ~2.9 km from the door
    assert (await facts_of(p.app, away["id"]))["attempt_proven"] is False
    breakdown = await failed(p, r, "VEHICLE_BREAKDOWN", at_door=True)  # never reached the door
    assert (await facts_of(p.app, breakdown["id"]))["attempt_proven"] is False
    stale = await failed(p, r, "CUSTOMER_REFUSED", at_door=True, stale_fix=True)  # an old fix proves nothing
    assert (await facts_of(p.app, stale["id"]))["attempt_m"] is None
    paid = {
        x["delivery_id"]: (x["amount_paise"], x["breakdown"]["attempt_proven"])
        for x in await earnings_rows(p.app, r.id)
    }
    assert paid == {
        door["id"]: (CARD["failed_attempt_paise"], True),
        away["id"]: (0, False),
        breakdown["id"]: (0, False),
        stale["id"]: (0, False),
    }
    assert (await p.earnings(r))["earnings_balance_paise"] == CARD["failed_attempt_paise"]
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def test_rate_cards_are_backdated_only_before_the_first_card_never_doubled_and_a_future_card_waits(
    p: PayFleet,
) -> None:
    now = await p.card()
    assert now.status_code == 201
    start = now.json()["data"]["effective_from"]
    before_first = await p.card(effective_from="2021-01-01T00:00:00Z")  # before the earliest card: allowed
    assert before_first.status_code == 201, before_first.text
    after_earliest = await p.card(effective_from="2022-01-01T00:00:00Z")  # in the past, after the earliest (2021)
    assert after_earliest.status_code == 422, after_earliest.text
    same_as_now = await p.card(effective_from=start)  # in the past by now, after the earliest card
    assert same_as_now.status_code == 422
    earlier_still = await p.card(effective_from="2020-01-01T00:00:00Z")
    assert earlier_still.status_code == 201
    future = await p.card(base_paise=9000, effective_from="2099-01-01T00:00:00Z")
    assert future.status_code == 201
    dup = await p.card(effective_from="2099-01-01T00:00:00Z")
    assert dup.status_code == 409 and err(dup) == "RIDER_RATE_CARD_CONFLICT"
    listed = await p.app.client.get(p.url("/rider-rate-cards"), headers=p.c.f.dispatcher.headers)
    assert listed.status_code == 200, listed.text
    cards = listed.json()["data"]
    assert [c["current"] for c in cards] == [False, True, False, False]  # newest first; only `now` is in force
    assert cards[1]["id"] == now.json()["data"]["id"]
    r = await p.c.f.rider(100)
    await delivered_far(p, r, 0)
    [row] = await earnings_rows(p.app, r.id)
    assert (row["card"], row["amount_paise"]) == (now.json()["data"]["id"], CARD["base_paise"])
    cashier = await p.c.app.client.post(
        p.url("/rider-rate-cards"), headers=p.c.cashier.headers, json=CARD
    )  # a cashier counts cash, never sets pay
    assert cashier.status_code == 403
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'rider_pay.rate_card.publish'") == 4


async def test_a_rider_reads_only_their_own_earnings_and_a_manager_reads_any_of_the_outlet(p: PayFleet) -> None:
    assert (await p.card()).status_code == 201
    a, b = await p.c.f.rider(100), await p.c.f.rider(300, bearing=90)  # a is clearly the nearest (no tie)
    await delivered_far(p, a, 0)
    assert (await p.earnings(b))["earnings_balance_paise"] == 0  # b sees b, not a
    view = await p.app.client.get(p.url(f"/riders/{a.id}/earnings"), headers=p.c.manager.headers)
    assert view.status_code == 200 and view.json()["data"]["earnings_balance_paise"] == CARD["base_paise"]
    by_rider = await p.app.client.get(p.url(f"/riders/{a.id}/earnings"), headers=b.headers)
    assert by_rider.status_code == 403  # rider:self only reaches /rider/earnings
    mine = await p.app.client.get(f"{RIDER}/earnings", headers=a.headers)
    assert count(mine) <= 6, count(mine)  # TBD: pinned exactly after the first real run
    other = await p.app.client.get(
        f"/api/v1/admin/outlets/{uuid.uuid4()}/riders/{a.id}/earnings", headers=p.accountant.headers
    )
    assert other.status_code == 404  # another outlet's path: the rider is not found there


# ================================================================ the variance review
async def short_variance(p: PayFleet, r: Rider, short: int) -> str:
    await p.c.open_shift(p.c.cashier)
    data = await p.short_settle(r, short)
    assert data["variance_paise"] == -short
    return str(data["variance_id"])


async def test_a_deduct_above_the_cap_takes_the_cap_carries_the_rest_and_a_waive_closes_it(p: PayFleet) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100)
    await delivered_far(p, r, 0)  # earns 10,000 this period: the 50 % cap = 5,000
    variance = await short_variance(p, r, 8_000)
    [item] = await p.review()
    assert (item["variance_id"], item["direction"], item["open_paise"]) == (variance, "SHORT", 8_000)
    assert item["counted_by"] == str(p.c.cashier.admin_id)
    # four eyes: the cashier who counted it, and the rider, never decide it
    by_cashier_role = await p.resolve(p.c.cashier, variance, "WAIVE", 8_000, 8_000)
    assert by_cashier_role.status_code == 403  # a cashier lacks rider_cash:review
    assert (await p.resolve(r.staff, variance, "WAIVE", 8_000, 8_000)).status_code == 403
    stale = await p.resolve(p.c.manager, variance, "DEDUCT", 5_000, 7_000)
    assert stale.status_code == 409 and err(stale) == "RIDER_VARIANCE_CHANGED"
    assert stale.json()["data"] == {"open_paise": 8_000}
    # the cap: 50 % of 10,000 earned, nothing deducted yet -> 5,000 of the 6,000 asked; the rest stays open
    deduct = await p.resolve(p.c.manager, variance, "DEDUCT", 6_000, 8_000)
    assert deduct.status_code == 200, deduct.text
    assert count(deduct) <= 16, count(deduct)  # TBD: pinned exactly after the first real run
    out = deduct.json()["data"]
    assert (out["requested_paise"], out["amount_paise"], out["capped"], out["open_paise"]) == (
        6_000,
        5_000,
        True,
        3_000,
    )
    assert (out["earnings_balance_paise"], out["shortfall_open_paise"]) == (5_000, 3_000)  # only what was deducted
    [item] = await p.review()
    assert item["open_paise"] == 3_000  # carried forward to a later decision
    again = await p.resolve(p.accountant, variance, "DEDUCT", 1, 3_000)  # the period cap is used up
    assert again.status_code == 409 and err(again) == "RIDER_DEDUCTION_CAP"
    assert again.json()["data"]["max_deductible_paise"] == 0
    waive = await p.resolve(p.accountant, variance, "WAIVE", 3_000, 3_000)
    assert waive.status_code == 200, waive.text
    assert await p.review() == []
    bal = await p.c.balance(r)
    assert bal["shortfall_open_paise"] == 0
    rows = await earnings_rows(p.app, r.id)
    assert [x["kind"] for x in rows] == ["EARNING", "DEDUCTION"] and rows[1]["amount_paise"] == -5_000
    mine = await p.earnings(r)
    assert mine["period"] == {"number": 1, "earned_paise": 10_000, "deducted_paise": 5_000, "deductible_paise": 0}
    closed = await p.resolve(p.accountant, variance, "WAIVE", 1, 0)
    assert closed.status_code == 409 and err(closed) == "RIDER_VARIANCE_NOT_OPEN"
    # a decided variance can no longer be reversed (its deposit's shift is still open)
    deposit_id = await db_val(p.app.db, "SELECT related_id::text FROM rider_cash_ledger WHERE id = $1::uuid", variance)
    refused = await p.c.reverse(p.c.manager, deposit_id)
    assert refused.status_code == 409 and err(refused) == "RIDER_CASH_NOT_REVERSIBLE"
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'rider_cash.resolve'") == 2
    await pay_invariant(p.app)


async def test_an_overage_is_confirmed_once_and_never_deducted(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await delivered_far(p, r, 0)
    await p.c.open_shift(p.c.cashier)
    held = (await p.c.balance(r))["cash_in_hand_paise"]
    over = await p.c.deposit(p.c.cashier, r, held + 500, held, "SETTLE", reason="CASH_FOUND")
    variance = over.json()["data"]["variance_id"]
    [item] = await p.review()
    assert (item["direction"], item["open_paise"], item["needs_review"]) == ("OVER", 0, True)
    wrong = await p.resolve(p.c.manager, variance, "DEDUCT", 500, 0)
    assert wrong.status_code == 422
    ok = await p.resolve(p.c.manager, variance, "CONFIRM")
    assert ok.status_code == 200, ok.text
    twice = await p.resolve(p.manager2, variance, "CONFIRM")
    assert twice.status_code == 409 and err(twice) == "RIDER_VARIANCE_NOT_OPEN"
    assert await p.review() == []
    assert (await p.c.balance(r))["cash_in_hand_paise"] == 0  # nothing credited to the rider
    await pay_invariant(p.app)


# ================================================================ adjustments
async def test_a_cash_adjustment_after_the_shift_closed_needs_a_second_person_and_settles_held_cash(
    p: PayFleet,
) -> None:
    r = await p.c.f.rider(100)
    d = await delivered_far(p, r, 0)
    held = d["cod_due_paise"]
    shift = await p.c.open_shift(p.c.cashier)
    part = await p.c.deposit(p.c.cashier, r, held // 2, held, "PARTIAL")
    deposit_id = part.json()["data"]["deposit_id"]
    rest = held - held // 2
    # the deposit's shift is still OPEN: correct it with a reversal, not an adjustment
    open_shift = await p.request_adjustment(p.c.manager, r, "CASH", -rest, related=deposit_id)
    assert open_shift.status_code == 409 and err(open_shift) == "RIDER_ADJUSTMENT_USE_REVERSAL"
    close = await p.app.client.post(
        p.url(f"/pos/shifts/{shift['id']}/close"),
        headers=p.c.cashier.headers,
        json={"counted_cash_paise": 100_000 + held // 2},
    )
    assert close.status_code == 200, close.text
    by_rider = await p.request_adjustment(r.staff, r, "CASH", -rest)
    assert by_rider.status_code == 403
    req = await p.request_adjustment(p.c.manager, r, "CASH", -rest, related=deposit_id)
    assert req.status_code == 201, req.text
    adj = req.json()["data"]
    assert adj["expires_at"] > adj["created_at"]
    assert (await p.decide(p.c.manager, adj)).status_code == 403  # the maker never checks
    pending = await p.app.client.get(
        p.url("/rider-adjustments"), headers=p.accountant.headers, params={"status": "REQUESTED"}
    )
    assert [a["id"] for a in pending.json()["data"]] == [adj["id"]]
    stale = await p.decide(p.manager2, {**adj, "version": adj["version"] + 1})
    assert stale.status_code == 409 and err(stale) == "STALE_VERSION"
    approved = await p.decide(p.manager2, adj)
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["status"] == "APPROVED"
    again = await p.decide(p.accountant, adj)
    assert again.status_code == 409 and err(again) == "ADJUSTMENT_NOT_PENDING"
    bal = await p.c.balance(r)
    assert (bal["cash_in_hand_paise"], bal["cash_held_since"]) == (0, None)
    states = await db_rows(
        p.app.db,
        "SELECT settlement_state FROM rider_cash_ledger WHERE rider_id = $1::uuid AND kind = 'COLLECTION'",
        r.id,
    )
    assert {s["settlement_state"] for s in states} == {"DEPOSITED"}  # nothing is with the rider any more
    # the closed drawer is untouched
    moves = await db_val(p.app.db, "SELECT count(*) FROM pos_cash_movements WHERE shift_id = $1::uuid", shift["id"])
    assert moves == 1
    await pay_invariant(p.app)


async def test_an_earnings_adjustment_is_approved_or_rejected_and_never_takes_the_balance_below_zero(
    p: PayFleet,
) -> None:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100)
    await delivered_far(p, r, 0)
    big = await p.request_adjustment(p.c.f.dispatcher, r, "EARNINGS", -(CARD["base_paise"] + 1))
    assert big.status_code == 201, big.text  # a delivery manager may ask
    short = await p.decide(p.accountant, big.json()["data"])
    assert short.status_code == 409 and err(short) == "RIDER_ADJUSTMENT_INSUFFICIENT"
    rejected = await p.decide(p.accountant, big.json()["data"], "reject")
    assert rejected.status_code == 200 and rejected.json()["data"]["status"] == "REJECTED"
    bonus = await p.request_adjustment(p.c.manager, r, "EARNINGS", 2_500)
    approved = await p.decide(p.accountant, bonus.json()["data"])
    assert approved.status_code == 200, approved.text
    assert count(approved) <= 16, count(approved)  # TBD: pinned exactly after the first real run
    mine = await p.earnings(r)
    assert mine["earnings_balance_paise"] == CARD["base_paise"] + 2_500
    assert mine["period"]["earned_paise"] == CARD["base_paise"]  # a bonus is not "earned" for the deduction cap
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action LIKE 'rider_pay.adjustment.%'") == 4
    await pay_invariant(p.app)


async def test_idempotency_keys_replay_a_request_and_a_decision_and_never_decide_twice(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    key = new_key()
    first = await p.request_adjustment(p.c.manager, r, "EARNINGS", 1_000, key=key)
    replay = await p.request_adjustment(p.c.manager, r, "EARNINGS", 1_000, key=key)
    assert first.status_code == 201 and replay.status_code == 201, replay.text
    assert replay.json()["data"] == first.json()["data"] and replay.json()["message"] == "Already requested"
    reused = await p.request_adjustment(p.c.manager, r, "EARNINGS", 2_000, key=key)
    assert reused.status_code == 409 and err(reused) == "IDEMPOTENCY_KEY_REUSED"
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_adjustments") == 1
    adj = first.json()["data"]
    dkey = new_key()
    approved = await p.decide(p.manager2, adj, key=dkey)
    assert approved.status_code == 200, approved.text
    twice = await p.decide(p.manager2, adj, key=dkey)  # a double tap: the first answer, nothing written
    assert twice.status_code == 200 and twice.json()["data"] == approved.json()["data"]
    assert twice.json()["message"] == "Already approved"
    fresh = await p.decide(p.manager2, adj)  # a NEW key on a decided adjustment: never twice
    assert fresh.status_code == 409 and err(fresh) == "ADJUSTMENT_NOT_PENDING"
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE kind = 'ADJUSTMENT'") == 1
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action LIKE 'rider_pay.adjustment.%'") == 2
    bad = await p.app.client.post(
        p.url(f"/riders/{r.id}/adjustments"),
        headers={**p.c.manager.headers, "Idempotency-Key": "no spaces!"},
        json={"target": "EARNINGS", "amount_paise": 1, "reason": "closed-shift correction"},
    )
    assert bad.status_code == 422
    await pay_invariant(p.app)


async def test_an_undecided_adjustment_expires_and_a_large_one_needs_head_office(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    old = (await p.request_adjustment(p.c.manager, r, "EARNINGS", 1_000)).json()["data"]
    await db_rows(
        p.app.db, "UPDATE rider_adjustments SET expires_at = now() - interval '1 second' WHERE id = $1", old["id"]
    )
    late = await p.decide(p.manager2, old)  # past expires_at, before the job ran
    assert late.status_code == 409 and err(late) == "RIDER_ADJUSTMENT_EXPIRED"
    async with UnitOfWork(p.app.container.session_factory) as uow:
        assert await expire_adjustments(uow) == 1
    async with UnitOfWork(p.app.container.session_factory) as uow:
        assert await expire_adjustments(uow) == 0  # idempotent
    status = await db_val(p.app.db, "SELECT status FROM rider_adjustments WHERE id = $1::uuid", old["id"])
    assert status == "EXPIRED"
    still = await p.decide(p.manager2, {**old, "version": old["version"] + 1}, "reject")
    assert still.status_code == 409 and err(still) == "RIDER_ADJUSTMENT_EXPIRED"
    large = p.app.container.settings.RIDER_ADJUSTMENT_LARGE_PAISE
    big = (await p.request_adjustment(p.c.manager, r, "EARNINGS", large + 1)).json()["data"]
    by_outlet = await p.decide(p.manager2, big)  # an outlet manager approves up to the threshold only
    assert by_outlet.status_code == 403 and err(by_outlet) == "RIDER_ADJUSTMENT_LARGE"
    by_head_office = await p.decide(p.accountant, big)
    assert by_head_office.status_code == 200, by_head_office.text
    small = (await p.request_adjustment(p.c.manager, r, "EARNINGS", large)).json()["data"]
    assert (await p.decide(p.manager2, small)).status_code == 200  # at the threshold: an outlet manager may
    assert (await p.earnings(r))["earnings_balance_paise"] == 2 * large + 1
    await pay_invariant(p.app)


# ================================================================ verifier
async def test_the_verifier_is_clean_then_finds_injected_drift(p: PayFleet) -> None:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100)
    await delivered_far(p, r, 3000)
    variance = await short_variance(p, r, 100)
    assert (await p.resolve(p.c.manager, variance, "DEDUCT", 100, 100)).status_code == 200
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_cash(session, p.app.container.settings) == []  # 9c-1's checks hold with 9c-2a rows
    # drift 1: a stored balance edited behind the ledger's back
    await db_rows(p.app.db, "UPDATE riders SET earnings_balance_paise = earnings_balance_paise + 7 WHERE id = $1", r.id)
    # drift 2: a mispriced EARNING (the ledger cannot be edited, so it is inserted) for a delivery not yet priced
    d = await delivered_far(p, r, 0, consume=False)
    await db_rows(
        p.app.db,
        "INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, delivery_id, rate_card_id,"
        " straight_m, breakdown) SELECT gen_random_uuid(), $1::uuid, home_outlet_id, 'EARNING', 99, $2::uuid,"
        " (SELECT id FROM rider_rate_cards LIMIT 1), 0, '{}'::jsonb FROM riders WHERE id = $1::uuid",
        r.id,
        d["id"],
    )
    # drift 3: a pending row for a delivery that is paid
    await db_rows(
        p.app.db,
        "INSERT INTO rider_earnings_pending (delivery_id, rider_id, outlet_id, finished_at, reason)"
        " SELECT id, rider_id, outlet_id, finished_at, 'NO_RATE_CARD' FROM deliveries WHERE id = $1::uuid",
        d["id"],
    )
    async with p.app.container.session_factory() as session, session.begin():
        problems = await verify_rider_earnings(session, p.app.container.settings)
    assert {x.check for x in problems} >= {"balance", "price", "pending"}


async def test_a_finished_delivery_neither_paid_nor_pending_is_reported_after_the_lag(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    d = await delivered_far(p, r, 0, consume=False)
    # not consumed: inside the lag it is not a problem, an hour later it is
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await db_rows(p.app.db, "UPDATE deliveries SET finished_at = now() - interval '1 hour' WHERE id = $1", d["id"])
    async with p.app.container.session_factory() as session, session.begin():
        [problem] = await verify_rider_earnings(session, p.app.container.settings)
    assert (problem.check, problem.ref) == ("unrecorded", d["id"])
    await consume_delivery_events(p.app)  # no card: it is parked, which is accounted for
    assert await pending_ids(p.app) == [d["id"]]
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    # a delivery finished before 9c-2a (no stored facts) is never paid and never reported
    await db_rows(p.app.db, "DELETE FROM rider_earnings_pending")
    await db_rows(p.app.db, "UPDATE deliveries SET straight_m = NULL WHERE id = $1", d["id"])
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
