"""
Delivery photos under concurrency (Phase 9c-3, ADR 0047), real Postgres + SeaweedFS:
  - three starts for ONE delivery at the same moment: exactly one wins (the CLAIM's conditional UPDATE re-evaluated
    under the row lock), the others get 409 DELIVERY_PHOTO_EXISTS and their uploads are ABORTED (compensation);
  - a start racing the handover (deliver) on the same delivery: both succeed (the window spans pickup to after the
    end), no deadlock, the delivery DELIVERED with the photo;
  - two purge runs at once over the same due photos: each photo purged exactly once (SKIP LOCKED), none left.
Run 20 times in a row (docs/CONCURRENCY.md).
"""

from __future__ import annotations

import asyncio

import pytest

from app.core.storage import S3StorageProvider
from app.modules.delivery.photos import purge_due
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_photo_support import PhotoFleet, gps_jpeg, photo_fleet
from tests.integration.media_support import media_settings, process_uploads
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


async def test_three_starts_for_one_delivery_at_once_leave_exactly_one_photo(p: PhotoFleet) -> None:
    r = await p.f.rider(100)
    _, d = await p.picked_up(r)
    data = gps_jpeg()
    results = await asyncio.wait_for(asyncio.gather(*(p.start(r, d["id"], data) for _ in range(3))), timeout=30)
    codes = sorted(x.status_code for x in results)
    assert codes == [201, 409, 409], [x.text for x in results]
    assert {x.json()["errors"][0]["code"] for x in results if x.status_code == 409} == {"DELIVERY_PHOTO_EXISTS"}
    [winner] = [x.json()["data"]["upload"]["id"] for x in results if x.status_code == 201]
    linked = await db_val(p.app.db, "SELECT photo_upload_id::text FROM deliveries WHERE id = $1::uuid", d["id"])
    assert linked == winner
    states = await db_rows(
        p.app.db, "SELECT state, count(*) AS n FROM file_uploads WHERE category = 'delivery_photo' GROUP BY state"
    )
    by_state = {s["state"]: s["n"] for s in states}
    # the losers either never created an upload (refused by the pre-check) or had it ABORTED by the compensation
    assert by_state.get("INITIATED") == 1 and set(by_state) <= {"INITIATED", "ABORTED"}, by_state


async def test_a_start_racing_the_handover_both_succeed(p: PhotoFleet, s3_bucket: str) -> None:
    r = await p.f.rider(100)
    placed, d = await p.picked_up(r)
    code = await p.f.customer_code(placed)
    started, delivered = await asyncio.wait_for(
        asyncio.gather(p.start(r, d["id"], gps_jpeg()), p.f.act(r, f"/deliveries/{d['id']}/deliver", code=code)),
        timeout=30,
    )
    assert started.status_code == 201, started.text
    assert delivered.status_code == 200, delivered.text
    [row] = await db_rows(
        p.app.db, "SELECT status, photo_upload_id IS NOT NULL AS has_photo FROM deliveries WHERE id = $1::uuid", d["id"]
    )
    assert (row["status"], row["has_photo"]) == ("DELIVERED", True)


async def test_two_purge_runs_at_once_purge_each_photo_once(p: PhotoFleet, s3_bucket: str) -> None:
    r = await p.f.rider(100, max_active=4)
    ids = []
    for _ in range(3):
        placed, d = await p.picked_up(r)
        assert (await p.upload(r, d["id"], gps_jpeg())).status_code == 200
        await p.deliver(r, placed, d)
        ids.append(d["id"])
    await process_uploads(p.app, s3_bucket)
    await db_rows(
        p.app.db, "UPDATE deliveries SET finished_at = now() - interval '31 days' WHERE photo_upload_id IS NOT NULL"
    )
    settings = media_settings(p.app, s3_bucket)
    a, b = S3StorageProvider(settings), S3StorageProvider(settings)
    try:
        runs = await asyncio.wait_for(
            asyncio.gather(
                purge_due(p.app.container.session_factory, a, settings),
                purge_due(p.app.container.session_factory, b, settings),
            ),
            timeout=60,
        )
    finally:
        await a.close()
        await b.close()
    assert sum(x["purged"] for x in runs) == 3  # each photo exactly once between the two runs
    left = await db_val(
        p.app.db, "SELECT count(*) FROM file_uploads WHERE category = 'delivery_photo' AND state <> 'PURGED'"
    )
    assert left == 0
