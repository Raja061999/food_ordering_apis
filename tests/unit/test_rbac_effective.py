"""EffectivePermissions decision order: super admin bypass -> deny wins -> global/outlet grant -> deny."""

from __future__ import annotations

from app.modules.rbac.effective import EffectivePermissions

A, B = "11111111-1111-7111-8111-111111111111", "22222222-2222-7222-8222-222222222222"


def _eff(rows: list[tuple[str, str | None, str | None, str | None]]) -> EffectivePermissions:
    return EffectivePermissions.from_rows("admin", rows)


def test_global_and_outlet_grants() -> None:
    eff = _eff([("grant", "order:read", None, "ADMIN"), ("grant", "kot:read", A, "CHEF")])
    assert eff.allows("order:read") and eff.allows("order:read", A) and eff.allows("order:read", B)
    assert eff.allows("kot:read", A)
    assert not eff.allows("kot:read", B)
    assert not eff.allows("kot:read")  # outlet grant never satisfies a global check


def test_deny_wins_at_its_scope() -> None:
    eff = _eff([("grant", "order:read", None, "ADMIN"), ("deny", "order:read", B, None)])
    assert eff.allows("order:read", A) and not eff.allows("order:read", B)
    eff = _eff(
        [("grant", "order:read", A, "MGR"), ("allow", "order:read", None, None), ("deny", "order:read", None, None)]
    )
    assert not eff.allows("order:read", A) and not eff.allows("order:read")


def test_super_admin_bypass_only_when_global() -> None:
    assert _eff([("grant", None, None, "SUPER_ADMIN")]).allows("anything:at_all", B)
    scoped = _eff([("grant", None, A, "SUPER_ADMIN")])
    assert not scoped.is_super_admin and not scoped.allows("anything:at_all", A)


def test_unknown_permission_is_denied_and_json_roundtrip() -> None:
    eff = _eff([("grant", "order:read", A, "MGR"), ("deny", "kot:read", None, None)])
    assert not eff.allows("nope:nope")
    assert EffectivePermissions.from_json(eff.to_json()) == eff
