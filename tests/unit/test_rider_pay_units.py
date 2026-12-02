"""
9c-2a units (no DB): the earning rule (DistanceRateCard: base + per road km beyond the included distance, half-up
integer rounding, the failed-attempt pay only with a proven attempt, integers only, every input in the breakdown),
its SQL mirror in the verifier against the Python rule on many inputs (evaluated with Python integer floor division,
which matches Postgres integer division on non-negative numbers; the same formula is ALSO executed by Postgres in
tests/integration/test_rider_pay_parity.py), the pay facts the finishing UPDATE measures (compiled SQL), the
deduction cap (percentage of the period, minus what was deducted, never above the balance, 0 = never), the
consumer's filter (only DeliveryDelivered / DeliveryFailed of a delivery), and the static data vs migration 0046.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import update
from sqlalchemy.dialects import postgresql

from app.common.static_data.checkout import IdempotencyScope
from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.delivery import DeliveryStatus, FailReason
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.rider_pay import (
    ATTEMPT_REASONS,
    AdjustmentStatus,
    AdjustmentTarget,
    EarningOutcome,
    PendingReason,
    Resolution,
)
from app.messaging.base_consumer import InboundRecord, Outcome
from app.modules.delivery.earnings import DistanceRateCard, RateTerms, deductible
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from app.modules.delivery.models import Delivery
from app.modules.delivery.pay_facts import finish_facts
from app.modules.delivery.pay_jobs import PRICE_SQL
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2]
CARD = RateTerms(base_paise=3000, per_km_paise=800, included_m=2000, failed_attempt_paise=1500, road_factor_bp=13500)
RULE = DistanceRateCard()


# ---------------------------------------------------------------- the rule
def test_a_delivery_pays_the_base_plus_the_road_km_beyond_the_included_distance() -> None:
    near = RULE.price(CARD, EarningOutcome.DELIVERED, 1000)  # 1.35 km of road: inside the included 2 km
    assert near.amount_paise == 3000 and near.breakdown["road_m"] == 1350 and near.breakdown["extra_m"] == 0
    far = RULE.price(CARD, EarningOutcome.DELIVERED, 4000)  # 5.4 km road, 3.4 km beyond -> 3.4 x 800 = 2720
    assert (far.amount_paise, far.breakdown["road_m"], far.breakdown["distance_paise"]) == (5720, 5400, 2720)
    assert far.breakdown["outcome"] == "DELIVERED" and far.breakdown["straight_m"] == 4000
    # every input of the price is in the breakdown: it can be recomputed without the card
    inputs = {k: far.breakdown[k] for k in ("base_paise", "per_km_paise", "included_m", "road_factor_bp", "straight_m")}
    again = RULE.price(
        RateTerms(inputs["base_paise"], inputs["per_km_paise"], inputs["included_m"], 0, inputs["road_factor_bp"]),
        EarningOutcome.DELIVERED,
        inputs["straight_m"],
    )
    assert again.amount_paise == far.amount_paise


def test_rounding_is_half_up_in_whole_metres_and_paise() -> None:
    card = RateTerms(0, 1, 0, 0, 10_000)  # 1 paisa per km, factor 1.0: the distance part = metres / 1000, rounded
    assert RULE.price(card, EarningOutcome.DELIVERED, 499).amount_paise == 0
    assert RULE.price(card, EarningOutcome.DELIVERED, 500).amount_paise == 1  # .5 rounds up
    assert RULE.price(card, EarningOutcome.DELIVERED, 1499).amount_paise == 1
    odd = RateTerms(0, 0, 0, 0, 13_333)  # 3 m x 1.3333 = 3.9999 -> 4; 1 m -> 1.3333 -> 1
    assert RULE.price(odd, EarningOutcome.DELIVERED, 3).breakdown["road_m"] == 4
    assert RULE.price(odd, EarningOutcome.DELIVERED, 1).breakdown["road_m"] == 1


def test_a_failed_delivery_pays_the_failed_attempt_only_with_a_proven_attempt_whatever_the_distance() -> None:
    for metres in (0, 4000, 150_000):
        e = RULE.price(CARD, EarningOutcome.FAILED, metres, attempt_proven=True)
        assert e.amount_paise == 1500
        assert e.breakdown == {
            "outcome": "FAILED",
            "straight_m": metres,
            "attempt_proven": True,
            "failed_attempt_paise": 1500,
        }
        unproven = RULE.price(CARD, EarningOutcome.FAILED, metres)  # no proof of an attempt at the door
        assert unproven.amount_paise == 0 and unproven.breakdown["attempt_proven"] is False
    with pytest.raises(ValueError, match="never negative"):
        RULE.price(CARD, EarningOutcome.DELIVERED, -1)


def test_the_pay_facts_are_measured_inside_the_finishing_update_and_proof_needs_a_door_reason() -> None:
    settings = make_settings(DELIVERY_ATTEMPT_RADIUS_M=150, DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS=300)

    def sql(target: DeliveryStatus, reason: str | None = None) -> str:
        stmt = update(Delivery).values(status=target.value, **finish_facts(settings, target, reason))
        return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())  # type: ignore[no-untyped-call]

    delivered = sql(DeliveryStatus.DELIVERED)
    assert "straight_m=(SELECT CAST(round(ST_Distance(outlets.location, orders.delivery_location)) AS INTEGER)" in (
        delivered
    )
    assert "orders.id = deliveries.order_id AND outlets.id = deliveries.outlet_id" in delivered  # correlated
    assert "attempt" not in delivered  # a delivered order needs no proof
    door = sql(DeliveryStatus.FAILED, FailReason.CUSTOMER_UNREACHABLE.value)
    assert "rider_positions.updated_at >= now() -" in door  # the SERVER's receive time, not the device's
    assert "attempt_proven=coalesce((SELECT" in door
    for reason in (FailReason.VEHICLE_BREAKDOWN, FailReason.OTHER):  # never reached the door: never proven
        assert "attempt_proven=false" in sql(DeliveryStatus.FAILED, reason.value)
    assert {r.value for r in FailReason} >= ATTEMPT_REASONS
    assert {FailReason.VEHICLE_BREAKDOWN.value, FailReason.OTHER.value}.isdisjoint(ATTEMPT_REASONS)


def _sql_price(sql: str, terms: RateTerms, outcome: EarningOutcome, straight_m: int, proven: bool) -> int:
    """Evaluate the verifier's CASE with Python integer floor division (Postgres integer division on these
    non-negative operands truncates = floors). The SQL text itself is parsed, so a change there is caught here."""
    expr = " ".join(sql.split())
    m = re.fullmatch(
        r"CASE WHEN d\.status = 'FAILED' THEN CASE WHEN d\.attempt_proven THEN c\.failed_attempt_paise ELSE 0 END"
        r" ELSE (.+) END",
        expr,
    )
    assert m, expr
    body = m.group(1)
    names = {
        "c.base_paise": terms.base_paise,
        "c.per_km_paise": terms.per_km_paise,
        "c.included_m": terms.included_m,
        "c.road_factor_bp": terms.road_factor_bp,
        "d.straight_m::bigint": straight_m,
    }
    for name, value in names.items():
        body = body.replace(name, str(value))
    body = body.replace("greatest(0,", "max(0,").replace("/", "//")
    if outcome is EarningOutcome.FAILED:
        return terms.failed_attempt_paise if proven else 0
    return int(eval(body, {"__builtins__": {}, "max": max}))  # noqa: S307 - our own constant SQL, digits only


@settings(max_examples=400, deadline=None)
@given(
    base=st.integers(0, 100_000),
    per_km=st.integers(0, 10_000),
    included=st.integers(0, 50_000),
    failed=st.integers(0, 100_000),
    factor=st.integers(10_000, 30_000),
    straight=st.integers(0, 200_000),
    outcome=st.sampled_from(list(EarningOutcome)),
    proven=st.booleans(),
)
def test_the_verifier_sql_prices_exactly_like_the_rule(
    base: int,
    per_km: int,
    included: int,
    failed: int,
    factor: int,
    straight: int,
    outcome: EarningOutcome,
    proven: bool,
) -> None:
    terms = RateTerms(base, per_km, included, failed, factor)
    expected = RULE.price(terms, outcome, straight, proven).amount_paise
    assert _sql_price(PRICE_SQL, terms, outcome, straight, proven) == expected


# ---------------------------------------------------------------- the deduction cap
def rider(balance: int, earned: int, deducted: int) -> Any:
    return SimpleNamespace(earnings_balance_paise=balance, earned_period_paise=earned, deducted_period_paise=deducted)


def test_the_deduction_cap_is_a_share_of_the_period_minus_what_was_deducted_and_never_above_the_balance() -> None:
    half = make_settings(RIDER_DEDUCTION_MAX_PCT=50)
    assert deductible(rider(10_000, 10_000, 0), half) == 5_000
    assert deductible(rider(7_000, 10_000, 3_000), half) == 2_000  # 5,000 - 3,000 already taken
    assert deductible(rider(1_000, 10_000, 0), half) == 1_000  # never more than the balance
    assert deductible(rider(4_000, 10_000, 6_000), half) == 0  # never negative (the cap was lowered meanwhile)
    assert deductible(rider(3, 3, 0), half) == 1  # floor: 1.5 -> 1
    assert deductible(rider(10_000, 10_000, 0), make_settings(RIDER_DEDUCTION_MAX_PCT=0)) == 0  # "never deduct"
    assert deductible(rider(10_000, 10_000, 0), make_settings(RIDER_DEDUCTION_MAX_PCT=100)) == 10_000


# ---------------------------------------------------------------- the consumer's filter
async def test_the_earnings_consumer_ignores_every_other_event_without_a_transaction() -> None:
    consumer = RiderEarningsConsumer(make_settings(), None, session_factory=None)  # type: ignore[arg-type]
    record = InboundRecord(topic="t", partition=0, offset=1, key=b"k", value=None, headers=[])
    for aggregate, event in (
        ("delivery", "DeliveryPickedUp"),
        ("delivery", "DeliveryCancelled"),
        ("rider", "RiderCashDeposited"),
        ("rider", "RiderEarningRecorded"),  # its own output: never priced again
        ("rider", "DeliveryDelivered"),  # the right name on the wrong aggregate
    ):
        env = SimpleNamespace(aggregate_type=aggregate, event_type=event, payload={"delivery_id": str(uuid.uuid4())})
        assert await consumer.consume(env, record) is Outcome.PROCESSED  # type: ignore[arg-type]


# ---------------------------------------------------------------- static data vs migration 0046
def test_the_enums_and_grants_agree_with_migration_0046() -> None:
    migration = (ROOT / "alembic/versions/0046_rider_pay_9c_2a.py").read_text()
    # 9c-2a's three kinds are 0046's; 9c-2b-1 (0047) swapped the CHECK to all five (test_rider_payout_units)
    assert "kind IN ('ADJUSTMENT', 'DEDUCTION', 'EARNING')" in migration
    for values, column in (
        (Resolution, "resolution IS NULL OR resolution"),
        (AdjustmentTarget, "target"),
        (AdjustmentStatus, "status"),
        (PendingReason, "reason"),
    ):
        assert f"{column} IN ('" + "', '".join(sorted(v.value for v in values)) + "')" in migration
    grants = {
        "rider_pay:read": ("ADMIN", "OUTLET_MANAGER", "DELIVERY_MANAGER", "ACCOUNTANT"),
        "rider_pay:manage": ("ADMIN", "OUTLET_MANAGER"),
        "rider_pay:adjust_request": ("ADMIN", "OUTLET_MANAGER", "DELIVERY_MANAGER"),
        "rider_pay:adjust_approve": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
        "rider_pay:adjust_approve_large": ("ADMIN", "ACCOUNTANT"),  # head office only: never an outlet manager
        "rider_cash:review": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
    }
    for code, roles in grants.items():
        assert f'"{code}": {roles}'.replace("'", '"') in migration
        holders = {r.value for r, spec in DEFAULT_ROLES.items() if Perm(code) in spec.permissions} - {"SUPER_ADMIN"}
        assert holders == set(roles), code
    # a rider never holds any of them; a cashier counts cash but never decides on it
    for code in grants:
        assert Perm(code) not in DEFAULT_ROLES[Role.RIDER].permissions
        assert Perm(code) not in DEFAULT_ROLES[Role.CASHIER].permissions


def test_the_idempotency_scope_and_the_one_earning_per_delivery_constraint_are_in_migration_0046() -> None:
    migration = (ROOT / "alembic/versions/0046_rider_pay_9c_2a.py").read_text()
    scopes = tuple(sorted(s.value for s in IdempotencyScope))
    assert f"SCOPES = {scopes}".replace("'", '"') in migration
    assert 'sa.UniqueConstraint("delivery_id", "kind", name="uq_rider_earnings_ledger_delivery_kind")' in migration
    assert "AND rate_card_id IS NOT NULL)" in migration  # an EARNING always names its card (no unpriced zero)
