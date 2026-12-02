"""NIGHTLY (non-blocking): validate takes about the same time whether a code exists or not. The blocking
anti-enumeration gate is the identical statement count (test_coupons.py); this is a secondary, statistical check, so
it compares MEDIANS of a few hundred interleaved requests with a generous tolerance and never runs in the PR job."""

from __future__ import annotations

import statistics
import time

import pytest

from tests.conftest import DbAppFactory
from tests.integration.coupon_support import CUSTOMER, create_coupon, customer, shop

pytestmark = [pytest.mark.db, pytest.mark.nightly, pytest.mark.timeout(300)]
RUNS = 300
# Generous: the medians may differ by 50 % of the faster one, or 3 ms, whichever is larger.
REL_TOLERANCE = 0.5
ABS_TOLERANCE_S = 0.003


async def test_validate_median_latency_does_not_reveal_code_existence(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_ENABLED=False, COUPON_VALIDATE_FAILURE_LIMIT=1_000_000)
    s = await shop(app)
    h, _ = await customer(app)
    await create_coupon(app, s.root, code="TIMEVALID")
    await create_coupon(app, s.root, code="TIMEDRAFT", activate=False)
    codes = {"valid": "TIMEVALID", "inactive": "TIMEDRAFT", "unknown": "TIME-NOPE"}
    samples: dict[str, list[float]] = {k: [] for k in codes}

    async def call(code: str) -> float:
        body = {"outlet_id": s.outlet, "items": [{"variant_id": s.biryani_large, "qty": 1}], "codes": [code]}
        start = time.perf_counter()
        resp = await app.client.post(f"{CUSTOMER}/coupons/validate", headers=h, json=body)
        elapsed = time.perf_counter() - start
        assert resp.status_code == 200
        return elapsed

    for code in codes.values():  # warm-up (auth principal cache, prepared statements)
        for _ in range(10):
            await call(code)
    for _ in range(RUNS):  # interleaved, so drift over time affects every outcome equally
        for name, code in codes.items():
            samples[name].append(await call(code))

    medians = {name: statistics.median(values) for name, values in samples.items()}
    print({k: f"{v * 1000:.2f} ms" for k, v in medians.items()})  # noqa: T201 - nightly report
    fastest, slowest = min(medians.values()), max(medians.values())
    assert slowest - fastest <= max(REL_TOLERANCE * fastest, ABS_TOLERANCE_S), medians
