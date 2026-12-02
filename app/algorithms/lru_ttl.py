"""
PURPOSE:    From-scratch LRU cache with per-entry TTL (SPEC 2.16): a hash map + a doubly-linked recency list.
LAYER:      algorithms (pure, no I/O, single-threaded: one asyncio event loop per worker)
DEPENDS ON: stdlib only
USED BY:    modules.coupons.validation (in-process fallback for the validate failure lockout when Redis is down)

Complexity:
  get / set / incr / ttl / delete : O(1) time (dict lookup + O(1) unlink/relink in the list)
  memory                          : O(capacity); the least-recently-used entry is evicted when full
Expiry is lazy (checked on access) plus opportunistic: every write first drops expired entries from the
least-recently-used end, so expired entries do not hold capacity while fresh ones get evicted.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(eq=False, slots=True)
class _Node[K, V]:
    key: K
    value: V
    expires_at: float
    prev: _Node[K, V] | None = field(default=None, repr=False)
    next: _Node[K, V] | None = field(default=None, repr=False)


class LruTtlCache[K, V]:
    """
    Bounded map with least-recently-used eviction and per-entry expiry.

    Params:
        capacity: maximum live entries (>= 1).
        ttl_s:    default lifetime of an entry.
        clock:    monotonic clock (injectable for tests).
    """

    def __init__(self, capacity: int, ttl_s: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        if capacity < 1 or ttl_s <= 0:
            raise ValueError("capacity must be >= 1 and ttl_s > 0")
        self.capacity = capacity
        self.ttl_s = ttl_s
        self._clock = clock
        self._map: dict[K, _Node[K, V]] = {}
        self._head: _Node[K, V] | None = None  # most recently used
        self._tail: _Node[K, V] | None = None  # least recently used
        self.evictions = 0

    def __len__(self) -> int:
        return len(self._map)

    # ------------------------------------------------------------ public API
    def get(self, key: K) -> V | None:
        node = self._live(key)
        if node is None:
            return None
        self._move_to_front(node)
        return node.value

    def set(self, key: K, value: V, ttl_s: float | None = None) -> None:
        now = self._clock()
        node = self._live(key)
        if node is not None:
            node.value, node.expires_at = value, now + (ttl_s or self.ttl_s)
            self._move_to_front(node)
            return
        self._purge_expired_tail(now)
        if len(self._map) >= self.capacity:
            self._evict_lru()
        node = _Node(key, value, now + (ttl_s or self.ttl_s))
        self._map[key] = node
        self._push_front(node)

    def ttl(self, key: K) -> float:
        """Seconds left (0.0 if missing or expired). Does not count as a use."""
        node = self._live(key)
        return 0.0 if node is None else max(0.0, node.expires_at - self._clock())

    def delete(self, key: K) -> None:
        node = self._map.pop(key, None)
        if node is not None:
            self._unlink(node)

    # ------------------------------------------------------------ internals
    def _live(self, key: K) -> _Node[K, V] | None:
        node = self._map.get(key)
        if node is None:
            return None
        if node.expires_at <= self._clock():
            self.delete(key)
            return None
        return node

    def _purge_expired_tail(self, now: float) -> None:
        # Expired entries are not necessarily at the tail (TTLs differ), but most are: cheap and bounded.
        while self._tail is not None and self._tail.expires_at <= now:
            self.delete(self._tail.key)

    def _evict_lru(self) -> None:
        if self._tail is not None:
            self.delete(self._tail.key)
            self.evictions += 1

    def _push_front(self, node: _Node[K, V]) -> None:
        node.prev, node.next = None, self._head
        if self._head is not None:
            self._head.prev = node
        self._head = node
        if self._tail is None:
            self._tail = node

    def _unlink(self, node: _Node[K, V]) -> None:
        if node.prev is not None:
            node.prev.next = node.next
        else:
            self._head = node.next
        if node.next is not None:
            node.next.prev = node.prev
        else:
            self._tail = node.prev
        node.prev = node.next = None

    def _move_to_front(self, node: _Node[K, V]) -> None:
        if self._head is not node:
            self._unlink(node)
            self._push_front(node)


class FixedWindowCounter:
    """
    Counter per key in a fixed window that starts at the first hit (the in-process twin of Redis
    `INCR key` + `EXPIRE key window NX`), bounded by an LruTtlCache.
    """

    def __init__(self, capacity: int, window_s: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._cache: LruTtlCache[str, int] = LruTtlCache(capacity, window_s, clock=clock)

    def incr(self, key: str) -> int:
        current = self._cache.get(key)
        if current is None:
            self._cache.set(key, 1)
            return 1
        remaining = self._cache.ttl(key)  # keep the window anchored at the first hit
        self._cache.set(key, current + 1, ttl_s=remaining)
        return current + 1

    def count(self, key: str) -> int:
        return self._cache.get(key) or 0

    def ttl(self, key: str) -> float:
        return self._cache.ttl(key)

    def __len__(self) -> int:
        return len(self._cache)
