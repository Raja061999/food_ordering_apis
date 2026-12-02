"""Clock-skew preflight (5c Part 0): the threshold rule, and the test-bucket teardown that must never turn a cleanup
failure (e.g. RequestTimeTooSkewed) into an ERROR that masks the tests' real result."""

from __future__ import annotations

import pytest

from scripts.clock_skew import THRESHOLD_S, problems
from tests.integration.conftest import BucketCleanupWarning, drop_bucket_quietly


def test_skew_above_the_threshold_is_a_problem_in_either_direction() -> None:
    assert THRESHOLD_S == 60.0
    assert problems({"postgres": 0.4, "s3": -59.9}) == []
    assert problems({"postgres": 61.0, "s3": -75.5}) == [
        "postgres clock is +61.0 s off the host",
        "s3 clock is -75.5 s off the host",
    ]


def test_a_skewed_bucket_cleanup_is_a_warning_naming_the_bucket_not_an_error() -> None:
    async def drop() -> None:
        raise RuntimeError("An error occurred (RequestTimeTooSkewed) when calling the DeleteBucket operation")

    with pytest.warns(BucketCleanupWarning, match=r"test-media-abc.*RequestTimeTooSkewed.*restart Docker Desktop"):
        drop_bucket_quietly("test-media-abc", drop)


def test_a_clean_bucket_cleanup_warns_nothing(recwarn: pytest.WarningsRecorder) -> None:
    calls: list[str] = []

    async def drop() -> None:
        calls.append("dropped")

    drop_bucket_quietly("test-media-abc", drop)
    assert calls == ["dropped"] and not recwarn.list
