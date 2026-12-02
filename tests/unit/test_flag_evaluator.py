"""Pure flag evaluation: order of checks and reason codes, sha256 bucketing (golden vectors, process-independent,
monotonic, uniform, uncorrelated between flags), subjects (customer / device / outlet), alias independence."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from app.common.static_data.feature_flags import (
    REGISTRY,
    Audience,
    FlagDefinition,
    FlagKey,
    FlagReason,
    SubjectKind,
)
from app.modules.flags.evaluator import FlagContext, FlagState, bucket, evaluate
from app.modules.flags.rules import RULES_ADAPTER, compile_rules
from tests.conftest import ROOT

ROUNDING = REGISTRY[FlagKey.COUPON_ROUNDING_V2]
STRIP = REGISTRY[FlagKey.CHECKOUT_PROMO_STRIP]


def state(
    key: str = ROUNDING.key.value,
    *,
    enabled: bool = True,
    kill: bool = False,
    bps: int = 10_000,
    rules: Sequence[Mapping[str, Any]] | None = None,
) -> FlagState:
    return FlagState(
        key=key,
        enabled=enabled,
        kill_switch=kill,
        rollout_bps=bps,
        rules=compile_rules(RULES_ADAPTER.validate_python(rules or [])),
        client_visible=False,
        version=1,
    )


def ctx(
    subject: str | None = "customer-0001", audience: Audience = Audience.CUSTOMER, outlet: str | None = None
) -> FlagContext:
    return FlagContext(subject_id=subject, audience=audience, outlet_id=outlet)


# ---------------------------------------------------------------- golden vectors (also checked with `shasum`)
@pytest.mark.parametrize(
    ("key", "subject", "expected"),
    [
        ("coupon.rounding_v2", "cust-0001", 1177),
        ("coupon.rounding_v2", "cust-0002", 5893),
        ("checkout.promo_strip", "cust-0001", 3810),
        ("checkout.promo_strip", "device-abcdef0123456789", 5223),
        ("coupon.rounding_v2", "01a14a85-a315-72f3-b981-dca4add4d4df", 6473),
    ],
)
def test_golden_vectors(key: str, subject: str, expected: int) -> None:
    assert bucket(key, subject) == expected


def test_buckets_do_not_depend_on_the_process_hash_seed() -> None:
    code = "from app.modules.flags.evaluator import bucket; print(bucket('coupon.rounding_v2', 'cust-0001'))"
    outputs = {
        subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-c", code],
            cwd=ROOT,
            env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for seed in ("0", "1", "4242")
    }
    assert outputs == {"1177"}


# ---------------------------------------------------------------- statistical properties
IDS = [str(uuid.UUID(int=i * 7919 + 13)) for i in range(10_000)]  # deterministic ids


def test_raising_the_percentage_only_adds_subjects() -> None:
    previous: set[str] = set()
    for bps in (0, 100, 1000, 2500, 5000, 7500, 9999, 10_000):
        on = {i for i in IDS if evaluate(ROUNDING, state(bps=bps), ctx(i)).value}
        assert previous <= on
        previous = on
    assert len(previous) == len(IDS)


def test_distribution_at_30_percent_is_within_1_5_points() -> None:
    on = sum(evaluate(ROUNDING, state(bps=3000), ctx(i)).value for i in IDS)
    assert abs(on / len(IDS) - 0.30) <= 0.015, on


def test_two_flags_bucket_independently() -> None:
    """At 50 % each, the overlap is ~25 % (independent), not ~50 % (same buckets) or ~0 % (complementary)."""
    a = {i for i in IDS if bucket(ROUNDING.key.value, i) < 5000}
    b = {i for i in IDS if bucket(STRIP.key.value, i) < 5000}
    overlap = len(a & b) / len(IDS)
    assert abs(overlap - 0.25) <= 0.015, overlap
    # and bucket values themselves are uncorrelated (Pearson r ~ 0)
    xs = [bucket(ROUNDING.key.value, i) for i in IDS]
    ys = [bucket(STRIP.key.value, i) for i in IDS]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    var = (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5
    assert abs(cov / var) < 0.03


# ---------------------------------------------------------------- order + reasons
def test_unconfigured_killed_and_disabled_serve_the_safe_default() -> None:
    assert evaluate(ROUNDING, None, ctx()).reason is FlagReason.NOT_CONFIGURED
    killed = evaluate(
        ROUNDING, state(kill=True, rules=[{"type": "allowlist", "subject_ids": ["customer-0001"]}]), ctx()
    )
    assert (killed.value, killed.reason) == (ROUNDING.default, FlagReason.KILL_SWITCH)  # kill beats the allowlist
    assert evaluate(ROUNDING, state(enabled=False), ctx()).reason is FlagReason.DISABLED


def test_no_subject_serves_the_default_never_a_random_bucket() -> None:
    result = evaluate(ROUNDING, state(bps=10_000), ctx(subject=None))
    assert (result.value, result.reason, result.bucket) == (False, FlagReason.NO_SUBJECT, None)


def test_denylist_beats_allowlist_beats_targeting_beats_percentage() -> None:
    rules = [
        {"type": "denylist", "subject_ids": ["customer-0001"]},
        {"type": "allowlist", "subject_ids": ["customer-0001", "customer-0002"]},
        {"type": "audience", "audiences": ["admin"]},
    ]
    s = state(bps=0, rules=rules)
    assert evaluate(ROUNDING, s, ctx("customer-0001")).reason is FlagReason.DENYLIST
    allowed = evaluate(ROUNDING, s, ctx("customer-0002"))
    assert (allowed.value, allowed.reason) == (True, FlagReason.ALLOWLIST)  # allowlist even at 0 % / wrong audience
    assert evaluate(ROUNDING, s, ctx("customer-0003")).reason is FlagReason.TARGETING_MISS


def test_outlet_targeting_and_percentage() -> None:
    outlet = str(uuid.uuid4())
    s = state(bps=10_000, rules=[{"type": "outlet", "outlet_ids": [outlet]}])
    assert evaluate(ROUNDING, s, ctx(outlet=outlet)).reason is FlagReason.ROLLOUT_IN
    assert evaluate(ROUNDING, s, ctx(outlet=str(uuid.uuid4()))).reason is FlagReason.TARGETING_MISS
    assert evaluate(ROUNDING, s, ctx(outlet=None)).reason is FlagReason.TARGETING_MISS
    assert evaluate(ROUNDING, state(bps=0), ctx()).reason is FlagReason.ROLLOUT_OUT


def test_outlet_flags_bucket_on_the_outlet() -> None:
    per_outlet = dataclasses.replace(ROUNDING, subject=SubjectKind.OUTLET)
    outlet = str(uuid.uuid4())
    results = {
        evaluate(per_outlet, state(bps=5000), ctx(subject=f"customer-{n:04d}", outlet=outlet)) for n in range(50)
    }
    assert len({r.value for r in results}) == 1  # every customer of the outlet sees the same value
    assert evaluate(per_outlet, state(), ctx(outlet=None)).reason is FlagReason.NO_SUBJECT


def test_bucketing_uses_the_internal_key_never_the_alias() -> None:
    renamed: FlagDefinition = dataclasses.replace(STRIP, public_name="a_completely_new_alias")
    s = state(STRIP.key.value, bps=5000)
    for subject in IDS[:500]:
        assert evaluate(STRIP, s, ctx(subject)) == evaluate(renamed, s, ctx(subject))
