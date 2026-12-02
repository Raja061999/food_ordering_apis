"""
PURPOSE:    Standalone demo of the Singleton pattern (thread-safe metaclass). No framework. Run:
                uv run python examples/patterns/01_singleton.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_singleton.py

In the real app the singletons (settings, DB engine, Redis) are NOT built like this; they are created once in
the FastAPI lifespan and held by app/core/container.py::AppContainer. See that docstring for why.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar


class SingletonMeta(type):
    """
    PATTERN: Singleton. A metaclass that makes every class using it return one shared instance.

    WHY: some resources must exist exactly once per process (a connection pool, a config registry).

    HOW TO EXTEND: `class MyThing(metaclass=SingletonMeta): ...`. For tests, call `SingletonMeta.reset()`.
        That reset hook is exactly the testability cost that made the real app prefer lifespan scoping.

    USED BY: this demo only. The app uses a lifespan-scoped AppContainer instead.
    """

    _instances: ClassVar[dict[type, Any]] = {}
    _lock: ClassVar[threading.Lock] = threading.Lock()

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        # SAFETY: double-checked locking. The fast path skips the lock once the instance exists; the
        # re-check inside the lock stops two threads that both saw "missing" from building two instances.
        if cls not in cls._instances:
            with cls._lock:
                if cls not in cls._instances:
                    cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]

    @classmethod
    def reset(cls) -> None:
        """Forget all instances (tests only)."""
        with cls._lock:
            cls._instances.clear()


class ConnectionPool(metaclass=SingletonMeta):
    """Pretend-expensive resource; counts how many times __init__ really ran."""

    init_calls: ClassVar[int] = 0

    def __init__(self, dsn: str = "postgresql://demo") -> None:
        type(self).init_calls += 1
        self.dsn = dsn


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=32) as pool:
        instances = list(pool.map(lambda _: ConnectionPool(), range(1_000)))
    print("distinct instances:", len({id(i) for i in instances}))  # 1
    print("__init__ calls:   ", ConnectionPool.init_calls)  # 1
    print("same object:      ", ConnectionPool() is instances[0])  # True
