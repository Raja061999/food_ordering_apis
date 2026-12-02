"""
Photo proof of delivery (Phase 9c-3, ADR 0047) on real Postgres + SeaweedFS, the REAL media pipeline (scan +
re-encode) run in-process for the files.uploaded events:
  - a rider adds a photo at the door; it becomes READY; EVERY route (the rider's, the staff's, the customer's, media's
    generic download-url) serves ONLY the re-encoded WebP: the original keeps its GPS, the served copy has none;
  - who may see it: the rider (theirs), the outlet's manager and a support agent (delivery:photo_read, every staff
    view audited), the order's customer; NOT another rider (404), a cashier or an ACCOUNTANT (explicit-only: 403),
    another customer (404), another outlet (403);
  - the window: from pickup until DELIVERY_PHOTO_WINDOW_MINUTES after the finish; one photo per delivery; a REJECTED
    one may be replaced;
  - media's generic upload route refuses the category (feature-only);
  - retention: past DELIVERY_PHOTO_RETENTION_DAYS (or never linked past the orphan age) the objects are deleted and
    the upload PURGED; the views then show PURGED with no link.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.storage import S3StorageProvider
from app.modules.delivery.photos import purge_due
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import bearer, login_admin, seed_admin
from tests.integration.cart_support import db_rows, db_val
from tests.integration.coupon_support import customer
from tests.integration.delivery_photo_support import (
    PhotoFleet,
    fetch,
    gps_jpeg,
    gps_of,
    image_format,
    photo_fleet,
)
from tests.integration.media_support import media_settings, process_uploads
from tests.integration.s3_support import s3_client, s3_settings

pytestmark = [pytest.mark.db, pytest.mark.s3]
ADMIN = "/api/v1/admin"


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


async def upload_row(p: PhotoFleet, delivery_id: str) -> dict[str, Any]:
    [row] = await db_rows(
        p.app.db,
        "SELECT f.id::text AS id, f.state, f.bucket, f.object_key, f.derivatives, f.owner_id::text AS owner_id"
        " FROM deliveries d JOIN file_uploads f ON f.id = d.photo_upload_id WHERE d.id = $1::uuid",
        delivery_id,
    )
    return dict(row)


async def objects(bucket: str, prefix: str) -> list[str]:
    async with s3_client() as s3:
        return [o["Key"] for o in (await s3.list_objects_v2(Bucket=bucket, Prefix=prefix)).get("Contents", [])]


async def ready_photo(p: PhotoFleet, s3_bucket: str) -> tuple[Any, Any, dict[str, Any]]:
    r = await p.f.rider(100)
    placed, d = await p.picked_up(r)
    done = await p.upload(r, d["id"], gps_jpeg())
    assert done.status_code == 200, done.text
    assert done.json()["data"]["state"] == "UPLOADED"
    results = await process_uploads(p.app, s3_bucket)
    assert [x.outcome for x in results.values()] == ["ready"]
    await p.deliver(r, placed, d)
    return r, placed, d


# ================================================================ the clean copy, everywhere
async def test_a_photo_at_the_door_is_served_only_as_its_clean_copy_on_every_route(
    p: PhotoFleet, s3_bucket: str
) -> None:
    r, placed, d = await ready_photo(p, s3_bucket)
    row = await upload_row(p, d["id"])
    assert row["state"] == "READY"
    async with s3_client() as s3:  # the original really carries the GPS position (the test can fail)
        original = await (await s3.get_object(Bucket=row["bucket"], Key=row["object_key"]))["Body"].read()
    assert gps_of(original), "the test image must carry GPS"

    served: list[bytes] = []
    mine = await p.mine(r, d["id"])
    assert mine.status_code == 200, mine.text
    assert mine.json()["data"]["state"] == "READY"
    served.append(await fetch(mine.json()["data"]["url"]))
    for who in (p.manager, p.support):
        resp = await p.staff_view(who, d["id"])
        assert resp.status_code == 200, resp.text
        served.append(await fetch(resp.json()["data"]["url"]))
    cust = await p.customer_view(placed)
    assert cust.status_code == 200, cust.text
    [view] = cust.json()["data"]
    assert (view["delivery_id"], view["attempt"], view["state"]) == (d["id"], 1, "READY")
    served.append(await fetch(view["url"]))
    # media's generic route (a super admin with media:manage + every permission) serves the clean copy too
    await seed_admin(p.app.db, email="photo-root@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(p.app.client, email="photo-root@example.com"))["access_token"])
    generic = await p.app.client.get(f"{ADMIN}/uploads/{row['id']}/download-url", headers=root)
    assert generic.status_code == 200, generic.text
    served.append(await fetch(generic.json()["data"]["url"]))
    proxied = await p.app.client.get(f"{ADMIN}/uploads/{row['id']}/content", headers=root)
    assert proxied.status_code == 200, proxied.text
    assert proxied.headers["content-type"].startswith("image/webp")
    served.append(proxied.content)

    for data in served:
        assert image_format(data) == "WEBP" and gps_of(data) == {}  # never the original, never a GPS position
    # every STAFF link was audited; the rider's and the customer's own reads are not staff reads
    audited = await db_val(
        p.app.db,
        "SELECT count(*) FROM audit_logs WHERE action = 'upload.download' AND entity_id = $1",
        row["id"],
    )
    assert audited == 4  # manager, support, the generic link, the content proxy
    # the delivery says it has a photo (to the dispatcher and to the customer), never what it shows
    detail = await p.app.client.get(p.url(f"/deliveries/{d['id']}"), headers=p.f.dispatcher.headers)
    assert detail.json()["data"]["has_photo"] is True
    order = await p.app.client.get(f"/api/v1/customer/orders/{placed.order_id}", headers=placed.buyer.headers)
    assert order.json()["data"]["delivery"]["has_photo"] is True
    # never in an event (so never in a live frame): no event holds the photo's keys, a link or its filename, and no
    # delivery event mentions it at all (media's own upload events carry ids and facts only, by its RULE)
    payloads = [r["p"] for r in await db_rows(p.app.db, "SELECT payload::text AS p FROM outbox_events")]
    for secret in (row["object_key"], f"derivatives/{row['id']}", "http", "door.jpg"):
        assert not [x for x in payloads if secret in x], secret
    delivery_mentions = await db_val(
        p.app.db,
        "SELECT count(*) FROM outbox_events WHERE topic = 'foodapp.delivery.events.v1'"
        " AND payload::text LIKE '%photo%'",
    )
    assert delivery_mentions == 0


# ================================================================ who may see it
async def test_only_the_rider_the_outlets_staff_with_the_permission_and_the_customer_see_it(
    p: PhotoFleet, s3_bucket: str
) -> None:
    r, placed, d = await ready_photo(p, s3_bucket)
    other_rider = await p.f.rider(300, bearing=90)
    assert (await p.mine(other_rider, d["id"])).status_code == 404  # not theirs: not found
    for who in (p.cashier, p.accountant):  # accountant reads everything readable, EXCEPT explicit-only permissions
        resp = await p.staff_view(who, d["id"])
        assert resp.status_code == 403, resp.text
    other_outlet = await p.staff_view(p.manager, d["id"], outlet=p.f.shop.other_outlet)
    assert other_outlet.status_code == 403, other_outlet.text
    someone_else, _ = await customer(p.app, phone="+919800000999")
    stranger = await p.app.client.get(
        f"/api/v1/customer/orders/{placed.order_id}/delivery/photos", headers=someone_else
    )
    assert stranger.status_code == 404, stranger.text
    assert (await p.mine(r, d["id"])).status_code == 200


# ================================================================ the window, one photo
async def test_a_photo_only_from_pickup_until_shortly_after_the_end_and_only_one(p: PhotoFleet, s3_bucket: str) -> None:
    r = await p.f.rider(100)
    placed = await p.f.order()
    await p.f.dispatch()
    d = await p.f.accept_next(r)
    early = await p.start(r, d["id"], gps_jpeg())
    assert early.status_code == 409 and early.json()["errors"][0]["code"] == "DELIVERY_PHOTO_WINDOW_CLOSED"
    await p.f.status(placed.order_id, "READY")
    assert (await p.f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
    await p.deliver(r, placed, d)  # after the end, inside the window: still allowed
    assert (await p.upload(r, d["id"], gps_jpeg())).status_code == 200
    again = await p.start(r, d["id"], gps_jpeg())
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "DELIVERY_PHOTO_EXISTS"
    # a delivery finished longer ago than the window: closed
    placed2, d2 = await p.picked_up(r)
    await p.deliver(r, placed2, d2)
    await db_rows(
        p.app.db, "UPDATE deliveries SET finished_at = now() - interval '31 minutes' WHERE id = $1::uuid", d2["id"]
    )
    late = await p.start(r, d2["id"], gps_jpeg())
    assert late.status_code == 409 and late.json()["errors"][0]["code"] == "DELIVERY_PHOTO_WINDOW_CLOSED"
    uploads = await db_val(p.app.db, "SELECT count(*) FROM file_uploads WHERE category = 'delivery_photo'")
    assert uploads == 1  # the refused starts created nothing (the pre-check refuses before any upload exists)


async def test_a_rejected_photo_may_be_replaced(p: PhotoFleet, s3_bucket: str) -> None:
    r = await p.f.rider(100)
    _, d = await p.picked_up(r)
    broken = b"\xff\xd8\xff" + b"\x00" * 5000  # JPEG magic bytes, undecodable: REJECTED by the pipeline
    assert (await p.upload(r, d["id"], broken)).status_code == 200
    results = await process_uploads(p.app, s3_bucket)
    assert [x.outcome for x in results.values()] == ["rejected"]
    mine = await p.mine(r, d["id"])
    assert (mine.json()["data"]["state"], mine.json()["data"]["url"]) == ("REJECTED", None)
    replaced = await p.upload(r, d["id"], gps_jpeg())
    assert replaced.status_code == 200, replaced.text
    await process_uploads(p.app, s3_bucket)
    assert (await upload_row(p, d["id"]))["state"] == "READY"


async def test_medias_generic_upload_route_refuses_a_delivery_photo(p: PhotoFleet) -> None:
    await seed_admin(p.app.db, email="photo-root2@example.com", roles=["SUPER_ADMIN"])
    root = bearer((await login_admin(p.app.client, email="photo-root2@example.com"))["access_token"])
    resp = await p.app.client.post(
        f"{ADMIN}/uploads",
        headers=root,
        json={"category": "delivery_photo", "filename": "door.jpg", "content_type": "image/jpeg", "size": 1000},
    )
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "UPLOAD_NOT_ALLOWED", resp.text


# ================================================================ retention
async def test_retention_deletes_the_objects_and_marks_the_photo_purged(p: PhotoFleet, s3_bucket: str) -> None:
    r, placed, d = await ready_photo(p, s3_bucket)
    row = await upload_row(p, d["id"])
    settings = media_settings(p.app, s3_bucket)
    storage = S3StorageProvider(settings)
    try:
        assert await purge_due(p.app.container.session_factory, storage, settings) == {"purged": 0}  # not due yet
        await db_rows(
            p.app.db, "UPDATE deliveries SET finished_at = now() - interval '31 days' WHERE id = $1::uuid", d["id"]
        )
        # an orphan: a photo upload never linked to a delivery (e.g. the loser of a race), older than the orphan age
        await db_rows(
            p.app.db,
            "INSERT INTO file_uploads (id, owner_audience, owner_id, category, state, bucket, object_key, filename,"
            " content_type, size_bytes, part_size, part_count, created_at, updated_at)"
            " VALUES (gen_random_uuid(), 'admin', $1::uuid, 'delivery_photo', 'READY', $2, 'delivery_photo/orphan',"
            " 'x.jpg', 'image/jpeg', 10, 10, 1, now() - interval '25 hours', now())",
            row["owner_id"],
            s3_bucket,
        )
        assert await purge_due(p.app.container.session_factory, storage, settings) == {"purged": 2}
        assert await purge_due(p.app.container.session_factory, storage, settings) == {"purged": 0}  # idempotent
    finally:
        await storage.close()
    assert await objects(s3_bucket, row["object_key"]) == []
    assert await objects(s3_bucket, f"derivatives/{row['id']}/") == []
    after = await upload_row(p, d["id"])
    assert (after["state"], after["derivatives"]) == ("PURGED", "{}")
    for resp in (await p.mine(r, d["id"]), await p.staff_view(p.manager, d["id"])):
        assert (resp.json()["data"]["state"], resp.json()["data"]["url"]) == ("PURGED", None)
    [view] = (await p.customer_view(placed)).json()["data"]
    assert (view["state"], view["url"]) == ("PURGED", None)
