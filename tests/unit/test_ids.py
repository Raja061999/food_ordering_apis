"""UUIDv7: correct version/variant bits, time-ordered, monotonic within a millisecond, unique."""

from __future__ import annotations

import time

from app.common.ids import uuid7, uuid7_timestamp_ms


def test_version_variant_and_timestamp() -> None:
    before = time.time_ns() // 1_000_000
    value = uuid7()
    after = time.time_ns() // 1_000_000
    assert value.version == 7
    assert value.variant == "specified in RFC 4122"
    assert before <= uuid7_timestamp_ms(value) <= after + 1


def test_monotonic_and_unique_in_tight_loop() -> None:
    ids = [uuid7() for _ in range(20_000)]
    assert ids == sorted(ids)  # sort order == creation order (B-tree friendly)
    assert len(set(ids)) == len(ids)
