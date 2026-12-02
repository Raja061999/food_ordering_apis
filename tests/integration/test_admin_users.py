"""Staff accounts on Postgres: create via reset flow (no password ever), offboarding, guards, listing, audit."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbApp
from tests.integration.auth_helpers import (
    ADMIN,
    PASSWORD,
    bearer,
    db_fetch,
    login_admin,
    seed_admin,
)

pytestmark = pytest.mark.db
USERS = "/api/v1/admin/users"
RBAC = "/api/v1/admin/rbac"


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


async def _root(app: DbApp) -> dict[str, str]:
    await seed_admin(app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    return bearer((await login_admin(app.client, email="root@example.com"))["access_token"])


async def _role_id(app: DbApp, name: str) -> str:
    return str((await db_fetch(app.db, "SELECT id FROM roles WHERE name = $1", name))[0]["id"])


async def test_create_sends_an_invite_and_never_returns_a_password(db_app: DbApp) -> None:
    root = await _root(db_app)
    cashier = await _role_id(db_app, "CASHIER")
    resp = await db_app.client.post(
        USERS, headers=root, json={"email": "Asha@Example.com", "name": "Asha Rao", "role_id": cashier}
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    assert data["user"]["email"] == "asha@example.com" and data["user"]["roles"] == ["CASHIER"]
    assert data["user"]["status"] == "INVITED" and data["user"]["is_active"] is False
    assert data["invite_sent_to"] == "a***@example.com" and data["invite_expires_in_s"] == 48 * 3600
    assert not {k for k in _keys(resp.json()) if "password" in k or "hash" in k or "token" in k}
    rows = await db_fetch(db_app.db, "SELECT password_hash, status FROM admin_users WHERE email = 'asha@example.com'")
    assert rows[0]["password_hash"] is None and rows[0]["status"] == "INVITED"
    # Accepting the emailed invite is covered in test_admin_invites.py.


async def test_create_rejects_a_chosen_password_and_super_admin(db_app: DbApp) -> None:
    root = await _root(db_app)
    with_password = await db_app.client.post(
        USERS, headers=root, json={"email": "x@example.com", "name": "X", "password": "i-pick-my-own"}
    )
    assert with_password.status_code == 422  # extra field forbidden
    super_role = await _role_id(db_app, "SUPER_ADMIN")
    sup = await db_app.client.post(
        USERS, headers=root, json={"email": "y@example.com", "name": "Y", "role_id": super_role}
    )
    assert sup.status_code == 409 and sup.json()["errors"][0]["code"] == "ROLE_NOT_EDITABLE"
    assert not await db_fetch(db_app.db, "SELECT 1 FROM admin_users WHERE email = 'y@example.com'")  # rolled back


async def test_create_with_initial_role_respects_no_escalation(db_app: DbApp) -> None:
    root = await _root(db_app)
    hr_role = (
        await db_app.client.post(
            f"{RBAC}/roles", headers=root, json={"name": "HR", "permissions": ["admin_user:create", "role:read"]}
        )
    ).json()["data"]["id"]
    hr_id = await seed_admin(db_app.db, email="hr@example.com")
    await db_app.client.post(f"{RBAC}/users/{hr_id}/roles", headers=root, json={"role_id": hr_role})
    hr = bearer((await login_admin(db_app.client, email="hr@example.com"))["access_token"])
    resp = await db_app.client.post(
        USERS,
        headers=hr,
        json={"email": "acc@example.com", "name": "Acc", "role_id": await _role_id(db_app, "ACCOUNTANT")},
    )
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "PRIVILEGE_ESCALATION"
    assert (
        await db_app.client.post(USERS, headers=hr, json={"email": "p@example.com", "name": "P"})
    ).status_code == 201


async def test_deactivated_admin_is_rejected_immediately(db_app: DbApp) -> None:
    root = await _root(db_app)
    staff_id = await seed_admin(db_app.db, email="leaver@example.com", roles=["SUPPORT_AGENT"])
    tokens = await login_admin(db_app.client, email="leaver@example.com")
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(tokens["access_token"]))).status_code == 200

    resp = await db_app.client.post(f"{USERS}/{staff_id}/deactivate", headers=root)
    assert resp.status_code == 200 and resp.json()["data"]["is_active"] is False
    me = await db_app.client.get(f"{ADMIN}/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 401 and me.json()["errors"][0]["code"] == "TOKEN_REVOKED"
    assert (
        await db_app.client.post(f"{ADMIN}/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401
    relogin = await db_app.client.post(f"{ADMIN}/login", json={"email": "leaver@example.com", "password": PASSWORD})
    assert relogin.status_code == 403 and relogin.json()["errors"][0]["code"] == "ACCOUNT_DISABLED"

    assert (await db_app.client.post(f"{USERS}/{staff_id}/activate", headers=root)).status_code == 200
    await login_admin(db_app.client, email="leaver@example.com")
    actions = [r["action"] for r in await db_fetch(db_app.db, "SELECT action FROM audit_logs ORDER BY created_at")]
    assert actions == ["admin_user.deactivate", "admin_user.activate"]


async def test_last_super_admin_and_self_cannot_be_deactivated(db_app: DbApp) -> None:
    root_id = await seed_admin(db_app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(db_app.client, email="root@example.com"))["access_token"])
    hr_id = await seed_admin(db_app.db, email="admin@example.com", roles=["ADMIN"])  # holds admin_user:update
    hr = bearer((await login_admin(db_app.client, email="admin@example.com"))["access_token"])
    last = await db_app.client.post(f"{USERS}/{root_id}/deactivate", headers=hr)
    assert last.status_code == 409 and last.json()["errors"][0]["code"] == "LAST_SUPER_ADMIN"
    own = await db_app.client.post(f"{USERS}/{hr_id}/deactivate", headers=hr)
    assert own.status_code == 403 and own.json()["errors"][0]["code"] == "SELF_MODIFICATION"
    # With a second super admin, the first can be offboarded.
    await seed_admin(db_app.db, email="root2@example.com", roles=["SUPER_ADMIN"])
    assert (await db_app.client.post(f"{USERS}/{root_id}/deactivate", headers=hr)).status_code == 200
    assert (await db_app.client.get(f"{ADMIN}/me", headers=root)).status_code == 401


async def test_list_keyset_filters_and_permission(db_app: DbApp) -> None:
    root = await _root(db_app)
    cashier = await _role_id(db_app, "CASHIER")
    for i in range(5):
        await seed_admin(db_app.db, email=f"cashier{i}@example.com", roles=["CASHIER"] if i % 2 == 0 else [])
    first = (await db_app.client.get(USERS, headers=root, params={"limit": 2})).json()["data"]
    second = (
        await db_app.client.get(USERS, headers=root, params={"limit": 2, "before_id": first["next_before_id"]})
    ).json()["data"]
    assert len(first["items"]) == 2 and len(second["items"]) == 2
    assert not {i["id"] for i in first["items"]} & {i["id"] for i in second["items"]}
    by_role = (await db_app.client.get(USERS, headers=root, params={"role_id": cashier})).json()["data"]["items"]
    assert sorted(i["email"] for i in by_role) == [
        "cashier0@example.com",
        "cashier2@example.com",
        "cashier4@example.com",
    ]
    found = (await db_app.client.get(USERS, headers=root, params={"q": "CASHIER3"})).json()["data"]["items"]
    assert [i["email"] for i in found] == ["cashier3@example.com"]
    assert (await db_app.client.get(USERS, headers=root, params={"limit": 1000})).status_code == 422
    listing = await db_app.client.get(USERS, headers=root)
    assert listing.headers["x-db-query-count"] == "3"  # session check + page + roles-of-page (no N+1)
    assert not {k for k in _keys(listing.json()) if "hash" in k or "password" in k}
    nobody = bearer((await login_admin(db_app.client, email="cashier1@example.com"))["access_token"])
    assert (await db_app.client.get(USERS, headers=nobody)).status_code == 403
