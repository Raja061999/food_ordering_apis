"""From-scratch LRU + TTL cache (SPEC 2.16) and the fixed-window counter built on it."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.algorithms.lru_ttl import FixedWindowCounter, LruTtlCache


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_get_set_and_expiry() -> None:
    clock = Clock()
    cache: LruTtlCache[str, int] = LruTtlCache(3, 10, clock=clock)
    cache.set("a", 1)
    assert cache.get("a") == 1 and cache.ttl("a") == 10
    clock.now += 9.9
    assert cache.get("a") == 1
    clock.now += 0.1
    assert cache.get("a") is None and len(cache) == 0


def test_least_recently_used_is_evicted() -> None:
    cache: LruTtlCache[str, int] = LruTtlCache(2, 60, clock=Clock())
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # a is now most recently used
    cache.set("c", 3)  # evicts b
    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (1, None, 3)
    assert cache.evictions == 1 and len(cache) == 2


def test_expired_entries_are_dropped_before_evicting_live_ones() -> None:
    clock = Clock()
    cache: LruTtlCache[str, int] = LruTtlCache(2, 60, clock=clock)
    cache.set("old", 1, ttl_s=1)
    cache.set("live", 2)
    clock.now += 2
    cache.set("new", 3)
    assert cache.get("live") == 2 and cache.get("new") == 3 and cache.evictions == 0


def test_invalid_parameters() -> None:
    with pytest.raises(ValueError, match="capacity"):
        LruTtlCache(0, 1)


def test_fixed_window_counter_is_anchored_at_the_first_hit() -> None:
    clock = Clock()
    counter = FixedWindowCounter(10, 600, clock=clock)
    assert [counter.incr("k") for _ in range(3)] == [1, 2, 3]
    clock.now += 599
    assert counter.incr("k") == 4 and counter.ttl("k") == pytest.approx(1)  # later hits do not extend the window
    clock.now += 1
    assert counter.count("k") == 0 and counter.incr("k") == 1


OPS = st.lists(
    st.tuples(st.sampled_from(["set", "get", "tick", "delete"]), st.integers(0, 6), st.integers(1, 5)),
    max_size=200,
)


@settings(max_examples=300, deadline=None)
@given(OPS)
def test_matches_a_reference_model(ops: list[tuple[str, int, int]]) -> None:
    """Never more than `capacity` live entries; a live key always returns its latest value; expiry is exact."""
    clock = Clock()
    cache: LruTtlCache[int, int] = LruTtlCache(4, 5, clock=clock)
    model: dict[int, tuple[int, float]] = {}  # key -> (value, expires_at); evicted keys may vanish from the cache
    for op, key, arg in ops:
        if op == "set":
            cache.set(key, arg)
            model[key] = (arg, clock.now + 5)
        elif op == "get":
            got = cache.get(key)
            if key in model and model[key][1] <= clock.now:
                assert got is None  # expired is never returned
            elif got is not None:
                assert got == model[key][0]  # present -> the latest value
        elif op == "tick":
            clock.now += arg
        else:
            cache.delete(key)
            model.pop(key, None)
        assert len(cache) <= 4
