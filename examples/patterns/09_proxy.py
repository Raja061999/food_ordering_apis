"""
PURPOSE:    Proxy demo: a caching proxy with the same interface as the menu repository (cache-aside, version bump).
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real: catalog/cache.py, rbac/cache.py,
            flags/service.py, media/proxy.py (access control).
"""

from __future__ import annotations

from typing import Protocol


class MenuRepository(Protocol):
    def menu(self, outlet: str) -> list[str]: ...


class DbMenuRepository:
    """The real subject: every call 'hits the database'."""

    def __init__(self) -> None:
        self.queries = 0
        self.data = {"koramangala": ["Biryani", "Kebab"]}

    def menu(self, outlet: str) -> list[str]:
        self.queries += 1
        return list(self.data[outlet])


class CachedMenuRepository:
    """
    PATTERN: Proxy. Same interface as the real subject; controls access to it (here: caching).
    WHY: callers keep calling `menu()`; the proxy decides when the database is needed. Invalidation is a version
        bump: old entries are never read again (no "delete every key" race).
    HOW TO EXTEND: other proxies with the same shape: access control (check, then delegate), lazy loading, metrics.
    USED BY: this demo; real: CachedProductRepository, PermissionCacheProxy, FlagService, ProtectedStorageProxy.
    """

    def __init__(self, real: MenuRepository) -> None:
        self.real = real
        self.version = 1
        self.cache: dict[tuple[str, int], list[str]] = {}

    def menu(self, outlet: str) -> list[str]:
        key = (outlet, self.version)
        if key not in self.cache:
            self.cache[key] = self.real.menu(outlet)
        return list(self.cache[key])

    def invalidate(self) -> None:
        self.version += 1  # every older key is now unreachable


if __name__ == "__main__":
    db = DbMenuRepository()
    repo = CachedMenuRepository(db)
    repo.menu("koramangala"), repo.menu("koramangala")
    db.data["koramangala"].append("Haleem")
    repo.invalidate()
    print(repo.menu("koramangala"), "queries:", db.queries)  # 2 queries for 3 reads
