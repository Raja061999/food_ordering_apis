"""
The verifier's pay formula EXECUTED BY POSTGRES against the Python rule (Phase 9c-2a, ADR 0044): the same 400-case
Hypothesis input space as the unit parity test (tests/unit/test_rider_pay_units.py), but here the SQL text of
pay_jobs.PRICE_SQL runs in the real database (its integer division, casts and greatest()), all cases in ONE query
(unnest over arrays), and every mismatch is reported at once. Plus the edges (zeros, the bounds, half-up ties).
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.common.static_data.rider_pay import EarningOutcome
from app.modules.delivery.earnings import DistanceRateCard, RateTerms
from app.modules.delivery.pay_jobs import PRICE_SQL
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows

pytestmark = pytest.mark.db
RULE = DistanceRateCard()

Case = tuple[
    int, int, int, int, int, int, str, bool
]  # base, per_km, included, failed, factor, straight, status, proven


def _hypothesis_cases(n: int = 400) -> list[Case]:
    """The unit test's strategy, collected (no shrinking needed: every mismatch is reported)."""
    cases: list[Case] = []

    @settings(max_examples=n, deadline=None, database=None)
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
    def collect(
        base: int,
        per_km: int,
        included: int,
        failed: int,
        factor: int,
        straight: int,
        outcome: EarningOutcome,
        proven: bool,
    ) -> None:
        cases.append((base, per_km, included, failed, factor, straight, outcome.value, proven))

    collect()
    return cases


EDGES: list[Case] = [
    (0, 0, 0, 0, 10_000, 0, "DELIVERED", False),
    (100_000, 10_000, 0, 100_000, 30_000, 200_000, "DELIVERED", False),  # every bound at once
    (0, 1, 0, 0, 10_000, 500, "DELIVERED", False),  # 0.5 paisa: half up -> 1
    (0, 1, 0, 0, 10_000, 499, "DELIVERED", False),
    (0, 0, 0, 0, 13_333, 3, "DELIVERED", False),  # 3.9999 road metres -> 4
    (3000, 800, 2000, 1500, 13_500, 4000, "FAILED", True),
    (3000, 800, 2000, 1500, 13_500, 4000, "FAILED", False),
]


async def _sql_prices(app: DbApp, cases: list[Case]) -> list[int]:
    cols = list(zip(*cases, strict=True))
    sql = f"""
        SELECT {PRICE_SQL} AS price
        FROM unnest($1::int[], $2::int[], $3::int[], $4::int[], $5::int[], $6::int[], $7::text[], $8::bool[])
             WITH ORDINALITY AS x(base_paise, per_km_paise, included_m, failed_attempt_paise, road_factor_bp,
                                  straight_m, status, attempt_proven, n)
        CROSS JOIN LATERAL (SELECT x.base_paise, x.per_km_paise, x.included_m, x.failed_attempt_paise,
                                   x.road_factor_bp) c
        CROSS JOIN LATERAL (SELECT x.status, x.straight_m, x.attempt_proven) d
        ORDER BY x.n
    """  # noqa: S608 - PRICE_SQL is our own constant
    rows = await db_rows(app.db, sql, *[list(c) for c in cols])
    return [int(r["price"]) for r in rows]


async def test_postgres_prices_every_case_exactly_like_the_python_rule(make_db_app: DbAppFactory) -> None:
    app = await make_db_app()
    cases = _hypothesis_cases() + EDGES
    assert len(cases) == 400 + len(EDGES)
    got = await _sql_prices(app, cases)
    mismatches: list[dict[str, Any]] = []
    for case, sql_price in zip(cases, got, strict=True):
        base, per_km, included, failed, factor, straight, status, proven = case
        terms = RateTerms(base, per_km, included, failed, factor)
        python = RULE.price(terms, EarningOutcome(status), straight, proven).amount_paise
        if python != sql_price:
            mismatches.append({"case": case, "python": python, "postgres": sql_price})
    assert mismatches == [], mismatches[:10]
