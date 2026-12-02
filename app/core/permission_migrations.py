"""
PURPOSE:    Reversible, audited permission renames for Alembic data migrations (one permission -> several).
LAYER:      core (migrations support)
DEPENDS ON: alembic.op, the `permissions` / `role_permissions` / `user_permission_overrides` / `audit_logs` /
            `migration_undo_log` tables
USED BY:    alembic/versions/0013 (coupon:manage), 0014 (feature_flag:manage)

FROZEN: applied migrations call these functions, so their behaviour must not change once a migration that uses them
        is shared (CLAUDE.md immutability rule). A different behaviour = a NEW function (e.g. `rename_permission_v2`),
        never an edit that would silently change what an old revision does.

Semantics
  upgrade  (`rename_permission`): every role / user override holding `old` gets every code in `new`; a DENY
           override becomes a DENY on all of them and DENY wins over an existing ALLOW; `old` is removed. Idempotent
           (no `old` -> no-op). What the rename DERIVED for codes that already existed (`predating`, e.g. coupon:read)
           is written to `migration_undo_log` so the downgrade can reverse exactly that. A human-readable entry goes
           to audit_logs (history only: nothing reads it back; audit_logs is pruned by retention).
  downgrade (`unrename_permission`): `old` is granted wherever a code in `restore_from` (default: every code CREATED
           by the rename) is held (DENY wins), the created codes are removed, and the undo rows are applied then
           deleted. Predating codes stay, minus exactly what the upgrade derived for them (otherwise a DENY on `old`
           would come back as an extra DENY on e.g. read access).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op

UNDO_KIND = "permission_rename"


def _ensure_permissions(codes: Sequence[str], descriptions: Mapping[str, str]) -> None:
    for code in codes:
        op.execute(
            sa.text(
                "INSERT INTO permissions (code, module, description) VALUES (:c, split_part(:c, ':', 1), :d) "
                "ON CONFLICT (code) DO NOTHING"
            ).bindparams(c=code, d=descriptions[code])
        )


def _audit(revision: str, old: str, new: Sequence[str], direction: str, counts: Mapping[str, int]) -> None:
    op.get_bind().execute(
        sa.text(
            "INSERT INTO audit_logs (id, actor_audience, action, entity_type, entity_id, before, after) "
            "VALUES (gen_random_uuid(), 'system', :a, 'permission', :o, CAST(:b AS jsonb), CAST(:f AS jsonb))"
        ),
        {
            "a": f"rbac.permission.{direction}",
            "o": old,
            "b": json.dumps({"permission": old if direction == "renamed" else list(new)}),
            "f": json.dumps(
                {"permissions": list(new) if direction == "renamed" else [old], **counts, "migration": revision}
            ),
        },
    )


def rename_permission(
    revision: str, old: str, new: Sequence[str], descriptions: Mapping[str, str], *, predating: Sequence[str] = ()
) -> None:
    """Upgrade step. `predating`: codes in `new` that exist before this revision (their derived rows are undone)."""
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM permissions WHERE code = :o"), {"o": old}).first() is None:
        return  # idempotent: nothing holds `old` (fresh database, or already renamed)
    _ensure_permissions(new, descriptions)
    roles = conn.execute(
        sa.text("SELECT count(*) FROM role_permissions WHERE permission_code = :o"), {"o": old}
    ).scalar_one()
    overrides = conn.execute(
        sa.text("SELECT count(*) FROM user_permission_overrides WHERE permission_code = :o"), {"o": old}
    ).scalar_one()
    undo: dict[str, Any] = {}
    for code in new:
        allow_before = {
            str(r[0])
            for r in conn.execute(
                sa.text("SELECT id FROM user_permission_overrides WHERE permission_code = :n AND effect = 'ALLOW'"),
                {"n": code},
            )
        }
        granted = conn.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_code) SELECT role_id, :n FROM role_permissions "
                "WHERE permission_code = :o ON CONFLICT DO NOTHING RETURNING role_id"
            ),
            {"o": old, "n": code},
        ).all()
        touched = conn.execute(
            sa.text(
                "INSERT INTO user_permission_overrides "
                "(id, admin_user_id, permission_code, effect, outlet_id, reason, created_at, created_by) "
                "SELECT gen_random_uuid(), admin_user_id, :n, effect, outlet_id, "
                "coalesce(reason, '') || ' [renamed from ' || :o || ']', created_at, created_by "
                "FROM user_permission_overrides WHERE permission_code = :o "
                "ON CONFLICT (admin_user_id, permission_code, outlet_id) DO UPDATE SET effect = 'DENY' "
                "WHERE EXCLUDED.effect = 'DENY' "  # SAFETY: a DENY is never weakened by the rename
                "RETURNING id, (xmax = 0) AS inserted"
            ),
            {"o": old, "n": code},
        ).all()
        if code in predating:
            undo[code] = {
                "role_grants": [str(r[0]) for r in granted],
                "overrides_created": [str(r[0]) for r in touched if r[1]],
                "overrides_escalated": [str(r[0]) for r in touched if not r[1] and str(r[0]) in allow_before],
            }
    conn.execute(sa.text("DELETE FROM user_permission_overrides WHERE permission_code = :o"), {"o": old})
    conn.execute(sa.text("DELETE FROM role_permissions WHERE permission_code = :o"), {"o": old})
    conn.execute(sa.text("DELETE FROM permissions WHERE code = :o"), {"o": old})
    conn.execute(
        sa.text(
            "INSERT INTO migration_undo_log (revision, direction, payload) VALUES (:r, 'upgrade', CAST(:p AS jsonb))"
        ),
        {"r": revision, "p": json.dumps({"kind": UNDO_KIND, "old": old, "new": list(new), "undo": undo})},
    )
    _audit(revision, old, new, "renamed", {"role_grants_moved": int(roles), "overrides_moved": int(overrides)})


def unrename_permission(
    revision: str,
    old: str,
    new: Sequence[str],
    descriptions: Mapping[str, str],
    *,
    predating: Sequence[str] = (),
    restore_from: Sequence[str] | None = None,
) -> None:
    """
    Downgrade step (see the module docstring). Applies, then deletes, this revision's undo rows for `old`.

    restore_from: which new codes bring `old` back (default: every code the rename created). Must be the codes that
        are as powerful as `old`: e.g. for feature_flag:manage only `update`, never `read` / `kill`, otherwise a
        read-only or on-call holder would be ESCALATED to the old all-powerful permission by a downgrade.
    """
    conn = op.get_bind()
    created = [c for c in new if c not in predating]
    sources = list(restore_from) if restore_from is not None else created
    if conn.execute(sa.text("SELECT 1 FROM permissions WHERE code = ANY(:w)"), {"w": created}).first() is None:
        return
    _ensure_permissions([old], descriptions)
    conn.execute(
        sa.text(
            "INSERT INTO role_permissions (role_id, permission_code) SELECT DISTINCT role_id, :o FROM role_permissions "
            "WHERE permission_code = ANY(:w) ON CONFLICT DO NOTHING"
        ),
        {"o": old, "w": sources},
    )
    conn.execute(
        sa.text(
            "INSERT INTO user_permission_overrides "
            "(id, admin_user_id, permission_code, effect, outlet_id, reason, created_at, created_by) "
            "SELECT DISTINCT ON (admin_user_id, outlet_id) gen_random_uuid(), admin_user_id, :o, effect, outlet_id, "
            "reason, created_at, created_by FROM user_permission_overrides WHERE permission_code = ANY(:w) "
            "ORDER BY admin_user_id, outlet_id, (effect = 'DENY') DESC "
            "ON CONFLICT (admin_user_id, permission_code, outlet_id) DO UPDATE SET effect = 'DENY' "
            "WHERE EXCLUDED.effect = 'DENY'"
        ),
        {"o": old, "w": sources},
    )
    conn.execute(sa.text("DELETE FROM user_permission_overrides WHERE permission_code = ANY(:w)"), {"w": created})
    conn.execute(sa.text("DELETE FROM role_permissions WHERE permission_code = ANY(:w)"), {"w": created})
    conn.execute(sa.text("DELETE FROM permissions WHERE code = ANY(:w)"), {"w": created})
    _apply_undo(revision, old)
    _audit(revision, old, new, "restored", {})


def _apply_undo(revision: str, old: str) -> None:
    """Reverse what the rename derived for predating codes, newest run first, then consume the rows."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, payload FROM migration_undo_log WHERE revision = :r AND direction = 'upgrade' "
            "AND payload->>'kind' = :k AND payload->>'old' = :o ORDER BY created_at DESC"
        ),
        {"r": revision, "k": UNDO_KIND, "o": old},
    ).all()
    for _row_id, payload in rows:
        for code, log in (payload.get("undo") or {}).items():
            if log["role_grants"]:
                conn.execute(
                    sa.text(
                        "DELETE FROM role_permissions WHERE permission_code = :c AND role_id = ANY(CAST(:r AS uuid[]))"
                    ),
                    {"c": code, "r": log["role_grants"]},
                )
            if log["overrides_created"]:
                conn.execute(
                    sa.text("DELETE FROM user_permission_overrides WHERE id = ANY(CAST(:i AS uuid[]))"),
                    {"i": log["overrides_created"]},
                )
            if log["overrides_escalated"]:
                conn.execute(
                    sa.text(
                        "UPDATE user_permission_overrides SET effect = 'ALLOW' "
                        "WHERE id = ANY(CAST(:i AS uuid[])) AND effect = 'DENY'"
                    ),
                    {"i": log["overrides_escalated"]},
                )
    if rows:
        conn.execute(
            sa.text("DELETE FROM migration_undo_log WHERE id = ANY(CAST(:i AS uuid[]))"),
            {"i": [str(r[0]) for r in rows]},
        )
