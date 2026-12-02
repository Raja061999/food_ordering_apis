"""RBAC on Postgres: allow/deny, outlet scope, deny overrides, cache invalidation, escalation, last super admin,
Redis-down fallback, customer tokens, audit rows, and query counts of the cached permission check."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import APIRouter
from structlog.testing import capture_logs

from app.common.ids import uuid7
from app.core.responses import ok
from app.modules.rbac.dependencies import AdminAccess, require_permissions
from tests.conftest import DbApp, DbAppFactory, ScratchDb
from tests.integration.auth_helpers import (
    bearer,
    db_fetch,
    login_admin,
    register_customer,
    seed_admin,
    seed_outlet,
)

pytestmark = pytest.mark.db
RBAC = "/api/v1/admin/rbac"
TEST = "/api/v1/admin/test"
OUTLET_A, OUTLET_B = uuid7(), uuid7()


@pytest.fixture(autouse=True)
async def _outlets(make_db_app: DbAppFactory, scratch_db: ScratchDb) -> None:
    """Outlet-scoped assignments need real outlets (FK user_roles.outlet_id -> outlets.id since 0008).
    Depends on make_db_app so it runs AFTER the per-test truncation."""
    for outlet in (OUTLET_A, OUTLET_B):
        await seed_outlet(scratch_db, outlet_id=outlet)


async def _role_id(app: DbApp, name: str) -> uuid.UUID:
    rows = await db_fetch(app.db, "SELECT id FROM roles WHERE name = $1", name)
    return rows[0]["id"]  # type: ignore[no-any-return]


async def _login(app: DbApp, email: str, *, roles: list[Any] | None = None) -> dict[str, str]:
    await seed_admin(app.db, email=email, roles=roles or [])
    return bearer((await login_admin(app.client, email=email))["access_token"])


async def _create_role(app: DbApp, root: dict[str, str], name: str, permissions: list[str]) -> str:
    resp = await app.client.post(f"{RBAC}/roles", headers=root, json={"name": name, "permissions": permissions})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["data"]["id"])


def _code(resp: Any) -> str:
    return str(resp.json()["errors"][0]["code"])


# ---------------------------------------------------------------- denied / allowed / invalidation
async def test_denied_then_allowed_after_assign_then_denied_after_revoke(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    staff_id = await seed_admin(db_app.db, email="staff@example.com")
    staff = bearer((await login_admin(db_app.client, email="staff@example.com"))["access_token"])

    denied = await db_app.client.get(f"{RBAC}/roles", headers=staff)  # also WARMS staff's permission cache
    assert denied.status_code == 403 and _code(denied) == "PERMISSION_DENIED"
    assert "role:read" in denied.json()["message"]

    role_id = await _create_role(db_app, root, "ROLE_READER", ["role:read"])
    assigned = await db_app.client.post(f"{RBAC}/users/{staff_id}/roles", headers=root, json={"role_id": role_id})
    assert assigned.status_code == 201
    # Immediately allowed: the warm cache entry was invalidated by the assignment (user version bump).
    assert (await db_app.client.get(f"{RBAC}/roles", headers=staff)).status_code == 200

    revoked = await db_app.client.delete(f"{RBAC}/users/{staff_id}/roles/{assigned.json()['data']['id']}", headers=root)
    assert revoked.status_code == 200
    assert (await db_app.client.get(f"{RBAC}/roles", headers=staff)).status_code == 403


async def test_role_definition_change_invalidates_every_holder(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    role_id = await _create_role(db_app, root, "READER", ["role:read"])
    holders = []
    for i in range(2):
        admin_id = await seed_admin(db_app.db, email=f"h{i}@example.com")
        await db_app.client.post(f"{RBAC}/users/{admin_id}/roles", headers=root, json={"role_id": role_id})
        holders.append(bearer((await login_admin(db_app.client, email=f"h{i}@example.com"))["access_token"]))
        assert (await db_app.client.get(f"{RBAC}/roles", headers=holders[-1])).status_code == 200  # warm caches
    await db_app.client.delete(f"{RBAC}/roles/{role_id}/permissions/role:read", headers=root)
    for headers in holders:  # global version bump: both see it at once
        assert (await db_app.client.get(f"{RBAC}/roles", headers=headers)).status_code == 403


# ---------------------------------------------------------------- outlet scope + deny overrides
def _outlet_router() -> APIRouter:
    router = APIRouter(prefix="/test")

    @router.get("/outlets/{outlet_id}/orders", description="Test only. Required permission: `order:read`.")
    @require_permissions("order:read", outlet_param="outlet_id")
    async def outlet_orders(outlet_id: uuid.UUID, access: AdminAccess) -> dict[str, Any]:
        return ok({"outlet": str(outlet_id), "scope": access.outlet_id})

    @router.get("/orders", description="Test only. Required permission: `order:read` (global).")
    @require_permissions("order:read")
    async def all_orders() -> dict[str, Any]:
        return ok([])

    return router


async def test_outlet_scoped_role_works_only_for_its_outlet(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(admin_router=_outlet_router())
    manager = await _login(app, "mgr@example.com", roles=[("OUTLET_MANAGER", OUTLET_A)])
    allowed = await app.client.get(f"{TEST}/outlets/{OUTLET_A}/orders", headers=manager)
    assert allowed.status_code == 200 and allowed.json()["data"]["scope"] == str(OUTLET_A)
    assert (await app.client.get(f"{TEST}/outlets/{OUTLET_B}/orders", headers=manager)).status_code == 403
    # A global endpoint needs a GLOBAL grant: an outlet-scoped one is not enough.
    assert (await app.client.get(f"{TEST}/orders", headers=manager)).status_code == 403


async def test_deny_override_wins_globally_and_per_outlet(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(admin_router=_outlet_router())
    root = await _login(app, "root@example.com", roles=["SUPER_ADMIN"])
    mgr_id = await seed_admin(
        app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", OUTLET_A), ("OUTLET_MANAGER", OUTLET_B)]
    )
    mgr = bearer((await login_admin(app.client, email="mgr@example.com"))["access_token"])
    url = TEST + "/outlets/{}/orders"
    assert (await app.client.get(url.format(OUTLET_B), headers=mgr)).status_code == 200

    deny_b = await app.client.put(
        f"{RBAC}/users/{mgr_id}/overrides",
        headers=root,
        json={"permission": "order:read", "effect": "DENY", "outlet_id": str(OUTLET_B)},
    )
    assert deny_b.status_code == 200
    assert (await app.client.get(url.format(OUTLET_A), headers=mgr)).status_code == 200
    assert (await app.client.get(url.format(OUTLET_B), headers=mgr)).status_code == 403  # deny beats the role grant

    await app.client.put(
        f"{RBAC}/users/{mgr_id}/overrides", headers=root, json={"permission": "order:read", "effect": "DENY"}
    )  # global deny
    assert (await app.client.get(url.format(OUTLET_A), headers=mgr)).status_code == 403
    overrides = (await app.client.get(f"{RBAC}/users/{mgr_id}/overrides", headers=root)).json()["data"]
    for override in overrides:
        await app.client.delete(f"{RBAC}/users/{mgr_id}/overrides/{override['id']}", headers=root)
    assert (await app.client.get(url.format(OUTLET_B), headers=mgr)).status_code == 200


# ---------------------------------------------------------------- no privilege escalation
async def test_escalation_is_blocked(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    delegator_role = await _create_role(db_app, root, "DELEGATOR", ["role:assign", "role:read", "order:read"])
    reader_role = await _create_role(db_app, root, "ORDER_READER", ["order:read"])
    delegator_id = await seed_admin(db_app.db, email="lead@example.com")
    await db_app.client.post(f"{RBAC}/users/{delegator_id}/roles", headers=root, json={"role_id": delegator_role})
    lead = bearer((await login_admin(db_app.client, email="lead@example.com"))["access_token"])
    target = await seed_admin(db_app.db, email="target@example.com")
    accountant = str(await _role_id(db_app, "ACCOUNTANT"))

    # A role holding permissions the delegator lacks.
    resp = await db_app.client.post(f"{RBAC}/users/{target}/roles", headers=lead, json={"role_id": accountant})
    assert resp.status_code == 403 and _code(resp) == "PRIVILEGE_ESCALATION"
    # An ALLOW override for something the delegator lacks.
    resp = await db_app.client.put(
        f"{RBAC}/users/{target}/overrides", headers=lead, json={"permission": "payment:read", "effect": "ALLOW"}
    )
    assert resp.status_code == 403 and _code(resp) == "PRIVILEGE_ESCALATION"
    # Self-escalation through the delegator's own user is equally impossible.
    resp = await db_app.client.post(f"{RBAC}/users/{delegator_id}/roles", headers=lead, json={"role_id": accountant})
    assert resp.status_code == 403
    # Granting what they DO hold is fine; DENY overrides are never escalation.
    assert (
        await db_app.client.post(f"{RBAC}/users/{target}/roles", headers=lead, json={"role_id": reader_role})
    ).status_code == 201
    assert (
        await db_app.client.put(
            f"{RBAC}/users/{target}/overrides", headers=lead, json={"permission": "payment:read", "effect": "DENY"}
        )
    ).status_code == 200
    # SUPER_ADMIN is never assignable through the API, not even by a super admin.
    super_role = str(await _role_id(db_app, "SUPER_ADMIN"))
    resp = await db_app.client.post(f"{RBAC}/users/{target}/roles", headers=root, json={"role_id": super_role})
    assert resp.status_code == 409 and _code(resp) == "ROLE_NOT_EDITABLE"


async def test_outlet_scoped_actor_can_grant_only_at_that_outlet(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    assigner = await _create_role(db_app, root, "ASSIGNER", ["role:assign"])
    reader = await _create_role(db_app, root, "ORDER_READER", ["order:read"])
    actor_id = await seed_admin(db_app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", OUTLET_A)])
    await db_app.client.post(f"{RBAC}/users/{actor_id}/roles", headers=root, json={"role_id": assigner})
    mgr = bearer((await login_admin(db_app.client, email="mgr@example.com"))["access_token"])
    target = await seed_admin(db_app.db, email="cashier@example.com")
    at_a = await db_app.client.post(
        f"{RBAC}/users/{target}/roles", headers=mgr, json={"role_id": reader, "outlet_id": str(OUTLET_A)}
    )
    assert at_a.status_code == 201
    for outlet in (str(OUTLET_B), None):  # other outlet, or global: escalation
        resp = await db_app.client.post(
            f"{RBAC}/users/{target}/roles", headers=mgr, json={"role_id": reader, "outlet_id": outlet}
        )
        assert resp.status_code == 403 and _code(resp) == "PRIVILEGE_ESCALATION"


# ---------------------------------------------------------------- super admin + system roles
async def test_last_super_admin_cannot_lose_the_role(db_app: DbApp) -> None:
    root_id = await seed_admin(db_app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(db_app.client, email="root@example.com"))["access_token"])
    admin = await _login(db_app, "admin@example.com", roles=["ADMIN"])  # holds role:assign
    assignment = (await db_app.client.get(f"{RBAC}/users/{root_id}/roles", headers=root)).json()["data"][0]["id"]
    resp = await db_app.client.delete(f"{RBAC}/users/{root_id}/roles/{assignment}", headers=admin)
    assert resp.status_code == 409 and _code(resp) == "LAST_SUPER_ADMIN"
    own = await db_app.client.delete(f"{RBAC}/users/{root_id}/roles/{assignment}", headers=root)
    assert own.status_code == 403 and _code(own) == "SELF_MODIFICATION"


async def test_two_super_admins_removing_each_other_concurrently_leaves_one(db_app: DbApp) -> None:
    ids = [await seed_admin(db_app.db, email=f"root{i}@example.com", roles=["SUPER_ADMIN"]) for i in range(2)]
    tokens = [
        bearer((await login_admin(db_app.client, email=f"root{i}@example.com"))["access_token"]) for i in range(2)
    ]
    assignments = [
        (await db_app.client.get(f"{RBAC}/users/{i}/roles", headers=tokens[0])).json()["data"][0]["id"] for i in ids
    ]
    # SAFETY: the advisory lock serializes the two removals; the second sees only one super admin left.
    results = await asyncio.gather(
        db_app.client.delete(f"{RBAC}/users/{ids[1]}/roles/{assignments[1]}", headers=tokens[0]),
        db_app.client.delete(f"{RBAC}/users/{ids[0]}/roles/{assignments[0]}", headers=tokens[1]),
    )
    assert sorted(r.status_code for r in results) in ([200, 403], [200, 409])  # loser: lost the role or LAST_SUPER
    left = await db_fetch(
        db_app.db,
        "SELECT count(*) AS n FROM user_roles ur JOIN roles r ON r.id = ur.role_id WHERE r.name = 'SUPER_ADMIN'",
    )
    assert left[0]["n"] == 1


async def test_super_admin_and_system_roles_are_protected(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    super_role, cashier = await _role_id(db_app, "SUPER_ADMIN"), await _role_id(db_app, "CASHIER")
    attempts = [
        db_app.client.patch(f"{RBAC}/roles/{super_role}", headers=root, json={"description": "x", "version": 1}),
        db_app.client.post(
            f"{RBAC}/roles/{super_role}/permissions", headers=root, json={"permissions": ["order:read"]}
        ),
        db_app.client.delete(f"{RBAC}/roles/{super_role}", headers=root),
        db_app.client.delete(f"{RBAC}/roles/{cashier}", headers=root),  # system role
        db_app.client.patch(f"{RBAC}/roles/{cashier}", headers=root, json={"name": "TILL", "version": 1}),
    ]
    for resp in await asyncio.gather(*attempts):
        assert resp.status_code == 409 and _code(resp) == "ROLE_NOT_EDITABLE", resp.text
    # System role permissions ARE editable, and description too.
    ok_resp = await db_app.client.patch(
        f"{RBAC}/roles/{cashier}", headers=root, json={"description": "Till operator", "version": 1}
    )
    assert ok_resp.status_code == 200 and ok_resp.json()["data"]["version"] == 2
    stale = await db_app.client.patch(f"{RBAC}/roles/{cashier}", headers=root, json={"description": "y", "version": 1})
    assert stale.status_code == 409 and _code(stale) == "STALE_VERSION"


async def test_custom_role_in_use_cannot_be_deleted(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    role_id = await _create_role(db_app, root, "TEMP", [])
    staff = await seed_admin(db_app.db, email="s@example.com")
    assignment = (
        await db_app.client.post(f"{RBAC}/users/{staff}/roles", headers=root, json={"role_id": role_id})
    ).json()["data"]["id"]
    assert _code(await db_app.client.delete(f"{RBAC}/roles/{role_id}", headers=root)) == "ROLE_IN_USE"
    await db_app.client.delete(f"{RBAC}/users/{staff}/roles/{assignment}", headers=root)
    assert (await db_app.client.delete(f"{RBAC}/roles/{role_id}", headers=root)).status_code == 200


# ---------------------------------------------------------------- Redis down, customer tokens, audit, query counts
async def test_redis_down_falls_back_to_postgres_and_still_fails_closed(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    nobody = await _login(db_app, "nobody@example.com")
    db_app.redis_server.connected = False
    with capture_logs() as logs:
        allowed = await db_app.client.get(f"{RBAC}/roles", headers=root)
        denied = await db_app.client.get(f"{RBAC}/roles", headers=nobody)
    assert allowed.status_code == 200
    assert denied.status_code == 403  # never "allow by default"
    warns = [e for e in logs if e["event"] == "rbac.permission_cache_unavailable"]
    assert len(warns) == 2 and all(w["log_level"] == "warning" for w in warns)


async def test_customer_token_is_rejected_on_rbac_routes(db_app: DbApp) -> None:
    customer = await register_customer(db_app.client)
    for path in ("/me/permissions", "/roles"):
        resp = await db_app.client.get(f"{RBAC}{path}", headers=bearer(customer["access_token"]))
        assert resp.status_code == 401 and _code(resp) == "WRONG_AUDIENCE"


async def test_rbac_writes_are_audited_atomically(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    staff = await seed_admin(db_app.db, email="s@example.com")
    role_id = await _create_role(db_app, root, "AUDITED", ["order:read"])
    resp = await db_app.client.post(
        f"{RBAC}/users/{staff}/roles",
        headers={**root, "X-Request-ID": "audit-test-0001"},
        json={"role_id": role_id, "outlet_id": str(OUTLET_A)},
    )
    assert resp.status_code == 201
    rows = await db_fetch(
        db_app.db,
        "SELECT action, entity_type, entity_id, before, after, request_id, actor_id "
        "FROM audit_logs ORDER BY created_at",
    )
    assert [r["action"] for r in rows] == ["role.create", "admin_user.role.assign"]
    assign = rows[1]
    assert assign["entity_id"] == str(staff) and assign["request_id"] == "audit-test-0001"
    assert '"roles": []' in assign["before"] and '"AUDITED"' in assign["after"] and str(OUTLET_A) in assign["after"]
    # A failed (rejected) write leaves no audit row: same transaction.
    await db_app.client.delete(f"{RBAC}/roles/{role_id}", headers=root)  # 409 ROLE_IN_USE
    assert len(await db_fetch(db_app.db, "SELECT 1 FROM audit_logs")) == 2


async def test_cached_permission_check_costs_zero_queries(db_app: DbApp) -> None:
    root = await _login(db_app, "root@example.com", roles=["SUPER_ADMIN"])
    cold = await db_app.client.get(f"{RBAC}/me/permissions", headers=root)
    warm = await db_app.client.get(f"{RBAC}/me/permissions", headers=root)
    # cold: admin session PK check + permission load; warm: ONLY the session PK check (RBAC from Redis).
    assert (cold.headers["x-db-query-count"], warm.headers["x-db-query-count"]) == ("2", "1")
    cold_roles = await db_app.client.get(f"{RBAC}/roles", headers=root)
    assert cold_roles.headers["x-db-query-count"] == "2"  # session check + the roles query; permission check: 0
    assert warm.json()["data"]["is_super_admin"] is True
