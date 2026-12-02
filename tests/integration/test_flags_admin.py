"""Feature-flag admin API on Postgres: registry-only keys, optimistic version (really increments; stale -> 409),
reason required, kill (feature_flag:kill: ON only, version optional) vs unkill (feature_flag:update), ADMIN can kill
but not raise a rollout, no-escalation when granting flag permissions, flag_changes + audit rows, revert, explain,
and the change applied to the handling process's snapshot immediately."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.common.static_data.feature_flags import FlagKey
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin
from tests.integration.coupon_support import sql

pytestmark = pytest.mark.db
FLAGS = "/api/v1/admin/feature-flags"
KEY = FlagKey.COUPON_ROUNDING_V2.value


async def _admin(app: DbApp, email: str, *, roles: tuple[str, ...] = (), allow: tuple[str, ...] = ()) -> dict[str, str]:
    admin_id = await seed_admin(app.db, email=email, roles=list(roles))
    for perm in allow:
        await sql(
            app.db,
            "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect) "
            "VALUES (gen_random_uuid(), $1, $2, 'ALLOW')",
            admin_id,
            perm,
        )
    return bearer((await login_admin(app.client, email=email))["access_token"])


async def _create(app: DbApp, h: dict[str, str], key: str = KEY) -> dict[str, Any]:
    resp = await app.client.post(FLAGS, headers=h, json={"key": key, "reason": "set up for the test"})
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def _patch(app: DbApp, h: dict[str, str], body: dict[str, Any], key: str = KEY) -> Any:
    return await app.client.patch(f"{FLAGS}/{key}", headers=h, json={"reason": "test change", **body})


async def test_registry_only_and_versions_really_increment(db_app: DbApp) -> None:
    root = await _admin(db_app, "root@example.com", roles=("SUPER_ADMIN",))
    unknown = await db_app.client.post(FLAGS, headers=root, json={"key": "made.up", "reason": "nope nope"})
    assert unknown.status_code == 404 and unknown.json()["errors"][0]["code"] == "FLAG_UNKNOWN"
    created = await _create(db_app, root)
    assert (created["version"], created["enabled"], created["rollout_bps"]) == (1, False, 0)
    dup = await db_app.client.post(FLAGS, headers=root, json={"key": KEY, "reason": "again again"})
    assert dup.status_code == 409 and dup.json()["errors"][0]["code"] == "FLAG_EXISTS"

    first = await _patch(db_app, root, {"version": 1, "enabled": True, "rollout_bps": 500})
    assert first.status_code == 200 and first.json()["data"]["version"] == 2
    second = await _patch(db_app, root, {"version": 2, "rollout_bps": 2500})
    assert second.status_code == 200 and second.json()["data"]["version"] == 3
    stale = await _patch(db_app, root, {"version": 2, "rollout_bps": 9999})
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    stored = await db_fetch(db_app.db, "SELECT version, rollout_bps FROM feature_flags WHERE key = $1", KEY)
    assert (stored[0]["version"], stored[0]["rollout_bps"]) == (3, 2500)

    no_reason = await db_app.client.patch(f"{FLAGS}/{KEY}", headers=root, json={"version": 3, "rollout_bps": 1})
    assert no_reason.status_code == 422
    as_float = await _patch(db_app, root, {"version": 3, "rollout_bps": 25.0})
    assert as_float.status_code == 422
    kill_via_patch = await _patch(db_app, root, {"version": 3, "kill_switch": True})
    assert kill_via_patch.status_code == 422  # kill state changes only via /kill and /unkill
    expose = await _patch(db_app, root, {"version": 3, "client_visible": True})
    assert expose.status_code == 422  # not registered as client_visible

    history = (await db_app.client.get(f"{FLAGS}/{KEY}", headers=root)).json()["data"]["history"]
    assert [h["action"] for h in history] == ["update", "update", "create"]
    assert history[0]["before"]["rollout_bps"] == 500 and history[0]["after"]["rollout_bps"] == 2500
    assert history[0]["reason"] == "test change" and history[0]["version_after"] == 3
    audit = await db_fetch(db_app.db, "SELECT action FROM audit_logs WHERE entity_type = 'feature_flag'")
    assert sorted(r["action"] for r in audit) == ["feature_flag.create", "feature_flag.update", "feature_flag.update"]


async def test_kill_and_unkill_permissions(db_app: DbApp) -> None:
    root = await _admin(db_app, "root@example.com", roles=("SUPER_ADMIN",))
    admin = await _admin(db_app, "admin@example.com", roles=("ADMIN",))
    killer = await _admin(db_app, "oncall@example.com", allow=("feature_flag:kill",))
    updater = await _admin(db_app, "release@example.com", allow=("feature_flag:update",))
    flag = await _create(db_app, root)
    flag = (await _patch(db_app, root, {"version": flag["version"], "enabled": True, "rollout_bps": 1000})).json()[
        "data"
    ]

    # ADMIN (read + kill): can read, cannot raise a rollout, cannot unkill
    assert (await db_app.client.get(FLAGS, headers=admin)).status_code == 200
    raise_ = await _patch(db_app, admin, {"version": flag["version"], "rollout_bps": 10_000})
    assert raise_.status_code == 403 and "feature_flag:update" in raise_.json()["errors"][0]["detail"]

    # kill: reason required; version OPTIONAL; a supplied stale version is still 409
    no_reason = await db_app.client.post(f"{FLAGS}/{KEY}/kill", headers=admin, json={})
    assert no_reason.status_code == 422
    stale = await db_app.client.post(
        f"{FLAGS}/{KEY}/kill", headers=admin, json={"reason": "incident 42", "version": flag["version"] - 1}
    )
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    killed = await db_app.client.post(f"{FLAGS}/{KEY}/kill", headers=admin, json={"reason": "incident 42"})
    assert killed.status_code == 200 and killed.json()["data"]["kill_switch"] is True
    version = killed.json()["data"]["version"]
    audits_before = len(await db_fetch(db_app.db, "SELECT 1 FROM audit_logs WHERE action = 'feature_flag.kill'"))
    again = await db_app.client.post(f"{FLAGS}/{KEY}/kill", headers=killer, json={"reason": "incident 42 again"})
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "FLAG_ALREADY_KILLED"
    assert (
        len(await db_fetch(db_app.db, "SELECT 1 FROM audit_logs WHERE action = 'feature_flag.kill'")) == audits_before
    )

    # unkill needs feature_flag:update: the kill-only user and ADMIN cannot, the update-only user can
    for who in (killer, admin):
        denied = await db_app.client.post(
            f"{FLAGS}/{KEY}/unkill", headers=who, json={"reason": "all clear", "version": version}
        )
        assert denied.status_code == 403
    missing_version = await db_app.client.post(f"{FLAGS}/{KEY}/unkill", headers=updater, json={"reason": "all clear"})
    assert missing_version.status_code == 422
    unkilled = await db_app.client.post(
        f"{FLAGS}/{KEY}/unkill", headers=updater, json={"reason": "all clear", "version": version}
    )
    assert unkilled.status_code == 200 and unkilled.json()["data"]["kill_switch"] is False
    not_killed = await db_app.client.post(
        f"{FLAGS}/{KEY}/unkill", headers=updater, json={"reason": "all clear", "version": version + 1}
    )
    assert not_killed.status_code == 409 and not_killed.json()["errors"][0]["code"] == "FLAG_NOT_KILLED"

    # a kill-only user has no other write
    assert (await _patch(db_app, killer, {"version": version + 1, "enabled": False})).status_code == 403


async def test_granting_flag_permissions_respects_no_escalation(db_app: DbApp) -> None:
    admin = await _admin(db_app, "admin@example.com", roles=("ADMIN",))
    target = await seed_admin(db_app.db, email="newbie@example.com")
    url = f"/api/v1/admin/rbac/users/{target}/overrides"
    escalate = await db_app.client.put(
        url, headers=admin, json={"permission": "feature_flag:update", "effect": "ALLOW"}
    )
    assert escalate.status_code == 403 and escalate.json()["errors"][0]["code"] == "PRIVILEGE_ESCALATION"
    held = await db_app.client.put(url, headers=admin, json={"permission": "feature_flag:kill", "effect": "ALLOW"})
    assert held.status_code == 200  # ADMIN holds kill, so it may grant kill


async def test_kill_of_an_unconfigured_flag_stores_it_killed(db_app: DbApp) -> None:
    admin = await _admin(db_app, "admin@example.com", roles=("ADMIN",))
    killed = await db_app.client.post(f"{FLAGS}/{KEY}/kill", headers=admin, json={"reason": "pre-emptive kill"})
    assert killed.status_code == 200
    data = killed.json()["data"]
    assert (data["configured"], data["kill_switch"], data["enabled"]) == (True, True, False)


async def test_revert_and_explain_and_local_apply(make_db_app: DbAppFactory) -> None:
    """Pub/sub OFF and a 60 s poll: the explain right after a write can only see it via the immediate local apply."""
    db_app = await make_db_app(FLAG_PUBSUB_ENABLED=False, FLAG_POLL_INTERVAL_S=60, FLAG_RESYNC_S=3600)
    root = await _admin(db_app, "root@example.com", roles=("SUPER_ADMIN",))
    flag = await _create(db_app, root)
    v = (await _patch(db_app, root, {"version": flag["version"], "enabled": True, "rollout_bps": 10_000})).json()[
        "data"
    ]["version"]
    subject = str(uuid.uuid4())
    explain = await db_app.client.get(f"{FLAGS}/{KEY}/explain", headers=root, params={"subject_id": subject})
    data = explain.json()["data"]
    assert (data["value"], data["reason"], data["rollout_bps"]) == (True, "ROLLOUT_IN", 10_000)
    assert 0 <= data["bucket"] < 10_000 and data["subject_used"] == subject  # applied locally, no wait for refresh

    v = (await _patch(db_app, root, {"version": v, "rollout_bps": 0})).json()["data"]["version"]
    reverted = await db_app.client.post(
        f"{FLAGS}/{KEY}/revert", headers=root, json={"reason": "bad ramp", "version": v}
    )
    assert reverted.status_code == 200 and reverted.json()["data"]["rollout_bps"] == 10_000
    history = (await db_app.client.get(f"{FLAGS}/{KEY}", headers=root)).json()["data"]["history"]
    assert history[0]["action"] == "revert" and history[0]["before"]["rollout_bps"] == 0
    after_revert = await db_app.client.get(f"{FLAGS}/{KEY}/explain", headers=root, params={"subject_id": subject})
    assert after_revert.json()["data"]["rollout_bps"] == 10_000  # local apply again, still no refresh
