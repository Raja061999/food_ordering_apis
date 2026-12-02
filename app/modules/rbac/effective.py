"""
PURPOSE:    EffectivePermissions: the resolved, serializable answer to "what may this admin do, and where?".
LAYER:      modules / rbac (domain)
DEPENDS ON: stdlib only
USED BY:    modules.rbac.cache (cached form), dependencies (checks), service (no-escalation rule)

Decision order for `allows(permission, outlet)`:
  1. global SUPER_ADMIN                      -> allow (bypass; overrides do not apply to super admins)
  2. DENY override, global or for `outlet`   -> deny  (RULE: deny always wins over any grant)
  3. grant (role or ALLOW override), global or for `outlet` -> allow
  4. otherwise                               -> deny  (fail closed)
`outlet=None` means "no outlet in this request": only GLOBAL grants count.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

GLOBAL = "*"  # scope marker for a global grant/deny in the serialized form


@dataclass(frozen=True, slots=True)
class OutletScope:
    """Outlets a permission covers. `only=None`: all outlets except `exclude`; else exactly `only`."""

    only: frozenset[str] | None
    exclude: frozenset[str]

    def contains(self, outlet_id: str) -> bool:
        """True if `outlet_id` is covered."""
        return outlet_id not in self.exclude if self.only is None else outlet_id in self.only


@dataclass(frozen=True, slots=True)
class EffectivePermissions:
    """Resolved permissions of one admin. `grants`/`denies`: permission -> scopes (GLOBAL or outlet id)."""

    admin_id: str
    is_super_admin: bool = False
    grants: dict[str, frozenset[str]] = field(default_factory=dict)
    denies: dict[str, frozenset[str]] = field(default_factory=dict)

    def allows(self, permission: str, outlet_id: str | None = None) -> bool:
        """See the module docstring for the decision order."""
        if self.is_super_admin:
            return True
        denied = self.denies.get(permission, frozenset())
        if GLOBAL in denied or (outlet_id is not None and outlet_id in denied):
            return False
        granted = self.grants.get(permission, frozenset())
        return GLOBAL in granted or (outlet_id is not None and outlet_id in granted)

    def allows_all(self, permissions: Iterable[str], outlet_id: str | None = None) -> bool:
        """True if every permission is allowed at that scope."""
        return all(self.allows(p, outlet_id) for p in permissions)

    def allows_somewhere(self, permission: str) -> bool:
        """True if the permission is allowed globally or for at least one outlet (list endpoints filter after)."""
        scope = self.outlet_scope(permission)
        return scope.only is None or bool(scope.only)

    def outlet_scope(self, permission: str) -> OutletScope:
        """Which outlets `permission` covers: every outlet (minus outlet DENYs) or an explicit set."""
        if self.is_super_admin:
            return OutletScope(only=None, exclude=frozenset())
        denied = self.denies.get(permission, frozenset())
        if GLOBAL in denied:
            return OutletScope(only=frozenset(), exclude=frozenset())
        granted = self.grants.get(permission, frozenset())
        if GLOBAL in granted:
            return OutletScope(only=None, exclude=denied)
        return OutletScope(only=frozenset(granted - denied), exclude=frozenset())

    def to_json(self) -> dict[str, Any]:
        """Cache form."""
        return {
            "admin_id": self.admin_id,
            "super": self.is_super_admin,
            "grants": {k: sorted(v) for k, v in self.grants.items()},
            "denies": {k: sorted(v) for k, v in self.denies.items()},
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> EffectivePermissions:
        """Inverse of to_json."""
        return cls(
            admin_id=str(data["admin_id"]),
            is_super_admin=bool(data["super"]),
            grants={k: frozenset(v) for k, v in data["grants"].items()},
            denies={k: frozenset(v) for k, v in data["denies"].items()},
        )

    @classmethod
    def from_rows(
        cls, admin_id: str, rows: Iterable[tuple[str, str | None, str | None, str | None]]
    ) -> EffectivePermissions:
        """
        Build from the loader's rows: (kind, permission_code, outlet_id, role_name), kind in {grant, allow, deny}.

        A global SUPER_ADMIN assignment row has kind=grant, role_name=SUPER_ADMIN, outlet_id=None.
        """
        grants: dict[str, set[str]] = {}
        denies: dict[str, set[str]] = {}
        is_super = False
        for kind, code, outlet_id, role_name in rows:
            scope = GLOBAL if outlet_id is None else str(outlet_id)
            if role_name == "SUPER_ADMIN" and outlet_id is None:
                is_super = True
            if code is None:
                continue  # role without permissions
            target = denies if kind == "deny" else grants
            target.setdefault(code, set()).add(scope)
        return cls(
            admin_id=admin_id,
            is_super_admin=is_super,
            grants={k: frozenset(v) for k, v in grants.items()},
            denies={k: frozenset(v) for k, v in denies.items()},
        )
