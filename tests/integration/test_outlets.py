"""Outlets on PostGIS: create + zone via API, serviceability inside/outside, nearby, invalid polygons, timings,
outlet-scoped RBAC with real outlets (manager of A cannot edit B), unknown outlet on role assignment, audit rows."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from tests.conftest import DbApp
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin, seed_outlet

pytestmark = pytest.mark.db
ADMIN = "/api/v1/admin"
CUSTOMER = "/api/v1/customer"
# Indiranagar, Bengaluru: outlet point and a ~3 km x 3 km zone around it.
LAT, LNG = 12.9719, 77.6412
ZONE = [[77.625, 12.957], [77.657, 12.957], [77.657, 12.987], [77.625, 12.987], [77.625, 12.957]]
INSIDE = {"lat": 12.975, "lng": 77.645}
OUTSIDE = {"lat": 12.93, "lng": 77.58}  # ~8 km away (Jayanagar)
OUTLET = {
    "code": "BLR-IND",
    "name": "Indiranagar Kitchen",
    "address_line": "12, 100 Feet Road",
    "city": "Bengaluru",
    "state_code": "29",
    "pincode": "560038",
    "lat": LAT,
    "lng": LNG,
    "timezone": "Asia/Kolkata",
    "fssai_number": "11223344556677",
    "gstin": "29ABCDE1234F1Z5",
}


async def _root(app: DbApp) -> dict[str, str]:
    await seed_admin(app.db, email="root@example.com", roles=["SUPER_ADMIN"])
    return bearer((await login_admin(app.client, email="root@example.com"))["access_token"])


async def create_active_outlet(app: DbApp, root: dict[str, str], **overrides: Any) -> str:
    """Create via API, activate, open, add the zone; returns the outlet id."""
    resp = await app.client.post(f"{ADMIN}/outlets", headers=root, json={**OUTLET, **overrides})
    assert resp.status_code == 201, resp.text
    outlet_id = str(resp.json()["data"]["id"])
    assert resp.json()["data"]["status"] == "DRAFT"
    assert (
        await app.client.patch(f"{ADMIN}/outlets/{outlet_id}", headers=root, json={"status": "ACTIVE"})
    ).status_code == 200
    assert (await app.client.post(f"{ADMIN}/outlets/{outlet_id}/open", headers=root)).status_code == 200
    zone = await app.client.post(
        f"{ADMIN}/outlets/{outlet_id}/zones",
        headers=root,
        json={
            "name": "Core",
            "area": {"type": "Polygon", "coordinates": [ZONE]},
            "fee_paise": 3000,
            "min_order_paise": 19900,
            "eta_minutes": 35,
        },
    )
    assert zone.status_code == 201, zone.text
    assert zone.json()["data"]["area"]["type"] == "Polygon"
    return outlet_id


async def test_serviceability_inside_and_outside_zone(db_app: DbApp) -> None:
    root = await _root(db_app)
    outlet_id = await create_active_outlet(db_app, root)

    inside = await db_app.client.get(f"{CUSTOMER}/serviceability", params=INSIDE)
    assert inside.status_code == 200, inside.text
    data = inside.json()["data"]
    assert data["serviceable"] is True
    assert data["options"][0]["outlet_id"] == outlet_id and data["options"][0]["fee_paise"] == 3000

    outside = await db_app.client.get(f"{CUSTOMER}/serviceability", params=OUTSIDE)
    assert outside.json()["data"] == {"serviceable": False, "options": []}


async def test_nearby_orders_by_distance_and_hides_inactive(db_app: DbApp) -> None:
    root = await _root(db_app)
    near = await create_active_outlet(db_app, root)
    far = await create_active_outlet(db_app, root, code="BLR-JAY", lat=12.925, lng=77.593)
    await seed_outlet(db_app.db, lat=12.972, lng=77.642, status="DRAFT")  # closest of all, but DRAFT

    resp = await db_app.client.get(f"{CUSTOMER}/outlets/nearby", params={**INSIDE, "radius_km": 15})
    ids = [o["id"] for o in resp.json()["data"]]
    assert ids == [near, far]
    assert resp.json()["data"][0]["distance_m"] < resp.json()["data"][1]["distance_m"]
    small = await db_app.client.get(f"{CUSTOMER}/outlets/nearby", params={**INSIDE, "radius_km": 2})
    assert [o["id"] for o in small.json()["data"]] == [near]
    too_far = await db_app.client.get(f"{CUSTOMER}/outlets/nearby", params={**INSIDE, "radius_km": 26})
    assert too_far.status_code == 422


async def test_invalid_polygons_rejected(db_app: DbApp) -> None:
    root = await _root(db_app)
    outlet_id = await create_active_outlet(db_app, root)
    bowtie = [[77.62, 12.95], [77.66, 13.00], [77.66, 12.95], [77.62, 13.00], [77.62, 12.95]]
    resp = await db_app.client.post(
        f"{ADMIN}/outlets/{outlet_id}/zones",
        headers=root,
        json={"name": "Bad", "area": {"type": "Polygon", "coordinates": [bowtie]}, "fee_paise": 0, "eta_minutes": 30},
    )
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "INVALID_GEOMETRY"
    assert "Self-intersection" in resp.json()["message"]
    open_ring = ZONE[:-1]
    resp = await db_app.client.post(
        f"{ADMIN}/outlets/{outlet_id}/zones",
        headers=root,
        json={
            "name": "Open",
            "area": {"type": "Polygon", "coordinates": [open_ring]},
            "fee_paise": 0,
            "eta_minutes": 30,
        },
    )
    assert resp.status_code == 422


async def test_timings_overnight_and_overlap(db_app: DbApp) -> None:
    root = await _root(db_app)
    outlet_id = await create_active_outlet(db_app, root)
    ok = await db_app.client.put(
        f"{ADMIN}/outlets/{outlet_id}/timings",
        headers=root,
        json={
            "windows": [
                {"weekday": 0, "opens_at": "11:00", "closes_at": "15:00"},
                {"weekday": 0, "opens_at": "18:00", "closes_at": "02:00"},
            ]
        },
    )
    assert ok.status_code == 200, ok.text
    overlap = await db_app.client.put(
        f"{ADMIN}/outlets/{outlet_id}/timings",
        headers=root,
        json={
            "windows": [
                {"weekday": 1, "opens_at": "11:00", "closes_at": "15:00"},
                {"weekday": 1, "opens_at": "14:00", "closes_at": "16:00"},
            ]
        },
    )
    assert overlap.status_code == 400
    got = await db_app.client.get(f"{ADMIN}/outlets/{outlet_id}/timings", headers=root)
    assert len(got.json()["data"]) == 2  # the rejected replace changed nothing
    holiday = await db_app.client.post(
        f"{ADMIN}/outlets/{outlet_id}/holidays", headers=root, json={"day": "2026-11-08", "reason": "Diwali"}
    )
    assert holiday.status_code == 201
    dup = await db_app.client.post(f"{ADMIN}/outlets/{outlet_id}/holidays", headers=root, json={"day": "2026-11-08"})
    assert dup.status_code == 409


async def test_manager_of_a_cannot_edit_b(db_app: DbApp) -> None:
    root = await _root(db_app)
    outlet_a = await create_active_outlet(db_app, root)
    outlet_b = await create_active_outlet(db_app, root, code="BLR-KOR")
    await seed_admin(db_app.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", UUID(outlet_a))])
    mgr = bearer((await login_admin(db_app.client, email="mgr@example.com"))["access_token"])

    assert (
        await db_app.client.patch(f"{ADMIN}/outlets/{outlet_a}", headers=mgr, json={"name": "Indiranagar Kitchen 2"})
    ).status_code == 200
    denied = await db_app.client.patch(f"{ADMIN}/outlets/{outlet_b}", headers=mgr, json={"name": "Hijack"})
    assert denied.status_code == 403 and denied.json()["errors"][0]["code"] == "PERMISSION_DENIED"
    assert (await db_app.client.post(f"{ADMIN}/outlets/{outlet_b}/close", headers=mgr)).status_code == 403
    assert (await db_app.client.get(f"{ADMIN}/outlets/{outlet_b}/zones", headers=mgr)).status_code == 403
    # list is filtered to the manager's outlets; create/delete need global outlet:create
    listed = await db_app.client.get(f"{ADMIN}/outlets", headers=mgr)
    assert [o["id"] for o in listed.json()["data"]] == [outlet_a]
    assert (
        await db_app.client.post(f"{ADMIN}/outlets", headers=mgr, json={**OUTLET, "code": "X-1"})
    ).status_code == 403
    assert (await db_app.client.delete(f"{ADMIN}/outlets/{outlet_a}", headers=mgr)).status_code == 403

    audit = await db_fetch(db_app.db, "SELECT action FROM audit_logs WHERE entity_id = $1 ORDER BY id", outlet_a)
    assert [r["action"] for r in audit] == ["outlet.create", "outlet.update", "outlet.open_state", "outlet.update"]


async def test_role_assignment_with_unknown_outlet_is_422(db_app: DbApp) -> None:
    root = await _root(db_app)
    target = await seed_admin(db_app.db, email="staff@example.com")
    role = (await db_fetch(db_app.db, "SELECT id FROM roles WHERE name = 'OUTLET_MANAGER'"))[0]["id"]
    resp = await db_app.client.post(
        f"{ADMIN}/rbac/users/{target}/roles",
        headers=root,
        json={"role_id": str(role), "outlet_id": "01900000-0000-7000-8000-000000000000"},
    )
    assert resp.status_code == 422, resp.text
