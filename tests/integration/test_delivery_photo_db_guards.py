"""
What the DATABASE refuses the APP ROLE on delivery photos (Phase 9c-3, migration 0049), with raw SQL on an app-role
connection (DML only: the role the API and the workers run as):
  - a photo on a delivery that has no rider -> CHECK photo_has_rider;
  - one upload as the photo of two deliveries -> the partial unique index uq_deliveries_photo_upload;
  - an upload in a state the lifecycle does not know -> CHECK state (PURGED is known); a category it does not know ->
    CHECK category (delivery_photo is known).
"""

from __future__ import annotations

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.delivery_photo_support import PhotoFleet, gps_jpeg, photo_fleet
from tests.integration.rider_pay_support import app_role
from tests.integration.s3_support import s3_settings

pytestmark = [pytest.mark.db, pytest.mark.s3]


@pytest.fixture
async def p(make_db_app: DbAppFactory, s3_bucket: str) -> PhotoFleet:
    app: DbApp = await make_db_app(
        **s3_settings(s3_bucket),
        RATE_LIMIT_AUTH=1000,
        RATE_LIMIT_ADMIN=100_000,
        RATE_LIMIT_DEFAULT=100_000,
        RATE_LIMIT_USER=100_000,
    )
    return await photo_fleet(app)


async def test_a_photo_needs_a_rider_and_belongs_to_one_delivery(p: PhotoFleet) -> None:
    r = await p.f.rider(100, max_active=2)
    _, d = await p.picked_up(r)
    _, d2 = await p.picked_up(r)  # the rider's second delivery: it has a rider
    assert (await p.start(r, d["id"], gps_jpeg())).status_code == 201
    upload = await db_val(p.app.db, "SELECT photo_upload_id FROM deliveries WHERE id = $1::uuid", d["id"])
    waiting = await p.f.order()  # created LAST, never dispatched: its delivery is UNASSIGNED, no rider
    other = await db_val(p.app.db, "SELECT id FROM deliveries WHERE order_id = $1::uuid", waiting.order_id)
    conn = await app_role(p.app)
    try:
        with pytest.raises(asyncpg.CheckViolationError, match="photo_has_rider"):
            await conn.execute("UPDATE deliveries SET photo_upload_id = $1 WHERE id = $2", upload, other)
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_deliveries_photo_upload"):
            await conn.execute("UPDATE deliveries SET photo_upload_id = $1 WHERE id = $2::uuid", upload, d2["id"])
    finally:
        await conn.close()


async def test_upload_states_and_categories_are_the_lifecycles(p: PhotoFleet) -> None:
    r = await p.f.rider(100)
    _, d = await p.picked_up(r)
    assert (await p.start(r, d["id"], gps_jpeg())).status_code == 201
    upload = await db_val(p.app.db, "SELECT photo_upload_id FROM deliveries WHERE id = $1::uuid", d["id"])
    conn = await app_role(p.app)
    try:
        await conn.execute("UPDATE file_uploads SET state = 'PURGED' WHERE id = $1", upload)  # a known state
        with pytest.raises(asyncpg.CheckViolationError, match="ck_file_uploads_state"):
            await conn.execute("UPDATE file_uploads SET state = 'DELETED' WHERE id = $1", upload)
        with pytest.raises(asyncpg.CheckViolationError, match="ck_file_uploads_category"):
            await conn.execute("UPDATE file_uploads SET category = 'selfie' WHERE id = $1", upload)
    finally:
        await conn.close()
