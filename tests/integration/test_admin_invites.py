"""Admin invites (single-use, hashed, 48 h link) and the Part 0 RBAC hardening: no self-modification, race-safe
last-SUPER_ADMIN protection for concurrent deactivation / revocation."""

from __future__ import annotations

import asyncio
import re

import pytest

from tests.conftest import DbApp
from tests.integration.auth_helpers import ADMIN, bearer, db_fetch, login_admin, seed_admin

pytestmark = pytest.mark.db
USERS = "/api/v1/admin/users"
RBAC = "/api/v1/admin/rbac"


async def _mailbox_token(app: DbApp, email: str) -> str:
    resp = await app.client.get("/debug/otp-mailbox", params={"destination": email, "channel": "email"})
    match = re.search(r"token=([A-Za-z0-9_\-]+)", resp.json()["data"]["body"])
    assert match, resp.text
    return match.group(1)


async def _invite(app: DbApp, email: str = "new@example.com") -> tuple[dict[str, str], str]:
    await seed_admin(app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(app.client, email="root@example.com"))["access_token"])
    resp = await app.client.post(USERS, headers=root, json={"email": email, "name": "New Admin"})
    assert resp.status_code == 201, resp.text
    return root, resp.json()["data"]["user"]["id"]


def _code(resp: object) -> str:
    return str(resp.json()["errors"][0]["code"])  # type: ignore[attr-defined]


# ---------------------------------------------------------------- invites
async def test_invite_accept_then_login_and_token_is_single_use(db_app: DbApp) -> None:
    await _invite(db_app)
    token = await _mailbox_token(db_app, "new@example.com")
    # Not usable before accepting: no password exists (dummy-hash path, generic 401).
    early = await db_app.client.post(f"{ADMIN}/login", json={"email": "new@example.com", "password": "anything"})
    assert early.status_code == 401
    stored = await db_fetch(db_app.db, "SELECT token_hash, purpose, expires_at - created_at AS ttl FROM action_tokens")
    assert stored[0]["token_hash"] != token and len(stored[0]["token_hash"]) == 64  # only the hash at rest
    assert stored[0]["purpose"] == "admin_invite" and stored[0]["ttl"].total_seconds() == pytest.approx(
        48 * 3600, abs=5
    )

    ok = await db_app.client.post(f"{ADMIN}/accept-invite", json={"token": token, "new_password": "first-passphrase"})
    assert ok.status_code == 200
    await login_admin(db_app.client, email="new@example.com", password="first-passphrase")
    again = await db_app.client.post(f"{ADMIN}/accept-invite", json={"token": token, "new_password": "second-pass-1"})
    assert again.status_code == 400 and _code(again) == "INVITE_INVALID"
    audit = await db_fetch(db_app.db, "SELECT action FROM audit_logs ORDER BY created_at")
    assert [r["action"] for r in audit] == ["admin_user.create", "admin_user.invite.accept"]


async def test_expired_invite_is_rejected(db_app: DbApp) -> None:
    await _invite(db_app)
    token = await _mailbox_token(db_app, "new@example.com")
    await db_fetch(db_app.db, "UPDATE action_tokens SET expires_at = now() - interval '1 second'")
    resp = await db_app.client.post(f"{ADMIN}/accept-invite", json={"token": token, "new_password": "first-passphrase"})
    assert resp.status_code == 400 and _code(resp) == "INVITE_INVALID"


async def test_resend_invalidates_the_old_link_and_needs_permission(db_app: DbApp) -> None:
    root, new_id = await _invite(db_app)
    old = await _mailbox_token(db_app, "new@example.com")
    nobody = await seed_admin(db_app.db, email="nobody@example.com")  # noqa: F841 - no roles
    nobody_h = bearer((await login_admin(db_app.client, email="nobody@example.com"))["access_token"])
    assert (await db_app.client.post(f"{USERS}/{new_id}/resend-invite", headers=nobody_h)).status_code == 403

    resend = await db_app.client.post(f"{USERS}/{new_id}/resend-invite", headers=root)
    assert resend.status_code == 200 and resend.json()["data"]["invite_expires_in_s"] == 48 * 3600
    new = await _mailbox_token(db_app, "new@example.com")
    assert new != old
    stale = await db_app.client.post(f"{ADMIN}/accept-invite", json={"token": old, "new_password": "first-passphrase"})
    assert _code(stale) == "INVITE_INVALID"
    assert (
        await db_app.client.post(f"{ADMIN}/accept-invite", json={"token": new, "new_password": "first-passphrase"})
    ).status_code == 200
    after = await db_app.client.post(f"{USERS}/{new_id}/resend-invite", headers=root)
    assert after.status_code == 409  # already accepted


async def test_concurrent_accepts_of_one_token_only_one_wins(db_app: DbApp) -> None:
    await _invite(db_app)
    token = await _mailbox_token(db_app, "new@example.com")
    results = await asyncio.gather(
        *[
            db_app.client.post(f"{ADMIN}/accept-invite", json={"token": token, "new_password": f"passphrase-{i:04d}"})
            for i in range(5)
        ]
    )
    assert sorted(r.status_code for r in results) == [200, 400, 400, 400, 400]


async def test_login_otps_still_expire_in_five_minutes(db_app: DbApp) -> None:
    await seed_admin(db_app.db, email="a@example.com")
    resp = await db_app.client.post(f"{ADMIN}/forgot-password", json={"email": "a@example.com"})
    assert resp.json()["data"]["expires_in_s"] == 300


# ---------------------------------------------------------------- no self-modification
async def test_admin_cannot_change_their_own_access(db_app: DbApp) -> None:
    await seed_admin(db_app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(db_app.client, email="root@example.com"))["access_token"])
    editor_role = (
        await db_app.client.post(
            f"{RBAC}/roles",
            headers=root,
            json={"name": "EDITOR", "permissions": ["role:manage", "role:assign", "role:read", "order:read"]},
        )
    ).json()["data"]["id"]
    other_role = (
        await db_app.client.post(f"{RBAC}/roles", headers=root, json={"name": "OTHER", "permissions": ["order:read"]})
    ).json()["data"]["id"]
    me_id = await seed_admin(db_app.db, email="ed@example.com")
    await db_app.client.post(f"{RBAC}/users/{me_id}/roles", headers=root, json={"role_id": editor_role})
    me = bearer((await login_admin(db_app.client, email="ed@example.com"))["access_token"])
    my_assignment = (await db_app.client.get(f"{RBAC}/users/{me_id}/roles", headers=me)).json()["data"][0]["id"]

    attempts = {
        "assign self": db_app.client.post(f"{RBAC}/users/{me_id}/roles", headers=me, json={"role_id": other_role}),
        "revoke own": db_app.client.delete(f"{RBAC}/users/{me_id}/roles/{my_assignment}", headers=me),
        "override self": db_app.client.put(
            f"{RBAC}/users/{me_id}/overrides", headers=me, json={"permission": "order:read", "effect": "DENY"}
        ),
        "edit held role": db_app.client.patch(
            f"{RBAC}/roles/{editor_role}", headers=me, json={"description": "mine", "version": 1}
        ),
        "grant to held role": db_app.client.post(
            f"{RBAC}/roles/{editor_role}/permissions", headers=me, json={"permissions": ["order:read"]}
        ),
        "strip held role": db_app.client.delete(f"{RBAC}/roles/{editor_role}/permissions/order:read", headers=me),
        "delete held role": db_app.client.delete(f"{RBAC}/roles/{editor_role}", headers=me),
    }
    results = dict(zip(attempts, await asyncio.gather(*attempts.values()), strict=True))
    assert {name: (r.status_code, _code(r)) for name, r in results.items()} == {
        name: (403, "SELF_MODIFICATION") for name in attempts
    }
    # Editing a role they do NOT hold is fine.
    ok = await db_app.client.patch(f"{RBAC}/roles/{other_role}", headers=me, json={"description": "x", "version": 1})
    assert ok.status_code == 200


# ---------------------------------------------------------------- race-safe last SUPER_ADMIN
async def _two_roots(app: DbApp) -> tuple[list[str], list[dict[str, str]]]:
    ids = [str(await seed_admin(app.db, email=f"root{i}@example.com", roles=["SUPER_ADMIN"])) for i in range(2)]
    tokens = [bearer((await login_admin(app.client, email=f"root{i}@example.com"))["access_token"]) for i in range(2)]
    return ids, tokens


async def _active_super_admins(app: DbApp) -> int:
    rows = await db_fetch(
        app.db,
        "SELECT count(*) AS n FROM user_roles ur JOIN roles r ON r.id = ur.role_id "
        "JOIN admin_users u ON u.id = ur.admin_user_id "
        "WHERE r.name = 'SUPER_ADMIN' AND ur.outlet_id IS NULL AND u.status = 'ACTIVE'",
    )
    return int(rows[0]["n"])


@pytest.mark.parametrize("rounds", range(5))
async def test_two_super_admins_deactivating_each_other_leaves_one(db_app: DbApp, rounds: int) -> None:
    ids, tokens = await _two_roots(db_app)
    results = await asyncio.gather(
        db_app.client.post(f"{USERS}/{ids[1]}/deactivate", headers=tokens[0]),
        db_app.client.post(f"{USERS}/{ids[0]}/deactivate", headers=tokens[1]),
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses[0] == 200 and statuses[1] in (401, 409), statuses  # loser: logged out, or LAST_SUPER_ADMIN
    assert await _active_super_admins(db_app) == 1


async def test_revoke_racing_deactivate_leaves_one(db_app: DbApp) -> None:
    ids, tokens = await _two_roots(db_app)
    assignment = (await db_app.client.get(f"{RBAC}/users/{ids[1]}/roles", headers=tokens[0])).json()["data"][0]["id"]
    await asyncio.gather(
        db_app.client.delete(f"{RBAC}/users/{ids[1]}/roles/{assignment}", headers=tokens[0]),
        db_app.client.post(f"{USERS}/{ids[0]}/deactivate", headers=tokens[1]),
    )
    assert await _active_super_admins(db_app) == 1
