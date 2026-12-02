"""
Rider location history (Phase 9b-1, ADR 0041): the first partitioned table.
  - partitions: the previous / current / next 2 UTC months exist with exact UTC bounds, the parent's PK, BRIN and FK on
    every child; `ensure` is idempotent; a fix lands in its month's partition; months past retention are dropped,
    recent ones never; the gauge counts the months ahead;
  - ingest: one batch = one history statement; duplicates (same device time) and too-old fixes are counted, not
    stored; a future fix refuses the batch; the newest fix wins the latest position, an older batch never moves it
    back; PUT /position is a batch of one;
  - the dispatcher's track: the delivery's window only, outlet-scoped, truncated past the limit, partition-pruned;
  - statement counts fixed for a batch of 1 and of 50.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.modules.delivery.partitions import maintain_location_partitions
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER, Fleet, Rider, fleet, near

pytestmark = pytest.mark.db


@pytest.fixture
async def lapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000,
        RATE_LIMIT_ADMIN=100_000,
        RATE_LIMIT_DEFAULT=100_000,
        RATE_LIMIT_USER=100_000,
        RIDER_TRACK_MAX_POINTS=10,
    )


@pytest.fixture
async def f(lapp: DbApp) -> Fleet:
    return await fleet(lapp)


def month(offset: int) -> datetime:
    now = datetime.now(UTC)
    y, m = divmod(now.year * 12 + now.month - 1 + offset, 12)
    return datetime(y, m + 1, 1, tzinfo=UTC)


def fixes(n: int, *, start: datetime | None = None, step_s: int = 5) -> list[dict[str, Any]]:
    t0 = start or (datetime.now(UTC) - timedelta(seconds=n * step_s))
    out = []
    for k in range(n):
        lat, lng = near(100 + k * 10)
        out.append(
            {"lat": lat, "lng": lng, "recorded_at": (t0 + timedelta(seconds=k * step_s)).isoformat(), "speed_kmh": 18}
        )
    return out


async def send(f: Fleet, r: Rider, batch: list[dict[str, Any]]) -> Any:
    return await f.app.client.post(f"{RIDER}/locations", headers=r.headers, json={"fixes": batch})


# ----------------------------------------------------------------------------------------------- partitions
async def test_months_exist_with_utc_bounds_and_the_parents_indexes(lapp: DbApp) -> None:
    rows = await db_rows(
        lapp.db,
        "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) AS bound FROM pg_inherits i JOIN pg_class c"
        " ON c.oid = i.inhrelid WHERE i.inhparent = 'rider_locations'::regclass ORDER BY 1",
    )
    expected = [f"rider_locations_y{month(k):%Y}m{month(k):%m}" for k in (-1, 0, 1, 2)]
    assert [r["relname"] for r in rows] == expected
    current = next(r for r in rows if r["relname"] == expected[1])
    assert f"FROM ('{month(0):%Y-%m-%d} 00:00:00+00') TO ('{month(1):%Y-%m-%d} 00:00:00+00')" in current["bound"]
    idx = await db_val(lapp.db, "SELECT string_agg(indexdef, ' | ') FROM pg_indexes WHERE tablename = $1", expected[1])
    assert "(rider_id, recorded_at)" in idx and "USING brin (recorded_at)" in idx
    fk = await db_val(
        lapp.db, "SELECT count(*) FROM pg_constraint WHERE conrelid = $1::regclass AND contype = 'f'", expected[1]
    )
    assert fk == 1
    assert await db_val(lapp.db, "SELECT rider_location_partitions_ensure(2)") == 0  # idempotent


async def test_a_fix_lands_in_its_months_partition_and_old_months_are_dropped(f: Fleet) -> None:
    r = await f.rider(100)
    prev = month(-1) + timedelta(hours=1)
    await db_val(
        f.app.db,
        "INSERT INTO rider_locations (rider_id, recorded_at, location) VALUES ($1::uuid, $2,"
        " ST_SetSRID(ST_MakePoint(77.64, 12.97), 4326)::geography)",
        r.id,
        prev,
    )
    where = await db_val(
        f.app.db, "SELECT tableoid::regclass::text FROM rider_locations WHERE rider_id = $1::uuid", r.id
    )
    assert where == f"rider_locations_y{month(-1):%Y}m{month(-1):%m}"
    # an ancient month (as if retention had been longer): dropped; recent ones kept; the gauge counts ahead
    await db_val(
        f.app.db,
        "CREATE TABLE rider_locations_y2020m01 PARTITION OF rider_locations"
        " FOR VALUES FROM ('2020-01-01 00:00+00') TO ('2020-02-01 00:00+00')",
    )
    run = await maintain_location_partitions(f.app.container.session_factory, f.app.container.settings)
    assert (run.created, run.dropped, run.months_ahead) == (0, 1, 2)
    assert await db_val(f.app.db, "SELECT to_regclass('rider_locations_y2020m01')") is None
    old = "SELECT count(*) FROM rider_locations WHERE rider_id = $1::uuid AND recorded_at < $2"
    assert await db_val(f.app.db, old, r.id, month(0)) == 1  # last month's fix survived the drop


# ----------------------------------------------------------------------------------------------- ingest
async def test_a_batch_is_stored_once_and_the_newest_fix_wins(f: Fleet) -> None:
    r = await f.rider(100)
    batch = fixes(3, start=datetime.now(UTC) + timedelta(seconds=1))  # newer than the rider's first position
    first = await send(f, r, batch)
    assert first.status_code == 200, first.text
    assert {k: first.json()["data"][k] for k in ("stored", "duplicates", "too_old", "latest_applied")} == {
        "stored": 3,
        "duplicates": 0,
        "too_old": 0,
        "latest_applied": True,
    }
    again = (await send(f, r, list(reversed(batch)))).json()["data"]  # a retry, any order
    assert (again["stored"], again["duplicates"], again["latest_applied"]) == (0, 3, False)
    older = (await send(f, r, fixes(2, start=datetime.now(UTC) - timedelta(minutes=30)))).json()["data"]
    assert (older["stored"], older["latest_applied"]) == (2, False)  # history yes, latest never moves back
    stale = (await send(f, r, fixes(1, start=datetime.now(UTC) - timedelta(days=3)))).json()["data"]
    assert (stale["stored"], stale["too_old"]) == (0, 1)
    future = await send(f, r, [*fixes(1), *fixes(1, start=datetime.now(UTC) + timedelta(hours=1))])
    assert future.status_code == 422
    assert await db_val(f.app.db, "SELECT count(*) FROM rider_locations WHERE rider_id = $1::uuid", r.id) == 5 + 1
    newest = await db_val(f.app.db, "SELECT recorded_at FROM rider_positions WHERE rider_id = $1::uuid", r.id)
    assert newest == datetime.fromisoformat(batch[-1]["recorded_at"])


async def test_one_position_is_a_batch_of_one_and_batches_are_capped(f: Fleet) -> None:
    r = await f.rider(100)  # Fleet.rider sent one PUT /position: it is in the history too
    assert await db_val(f.app.db, "SELECT count(*) FROM rider_locations WHERE rider_id = $1::uuid", r.id) == 1
    too_many = await send(f, r, fixes(f.app.container.settings.RIDER_LOCATION_BATCH_MAX + 1, step_s=1))
    assert too_many.status_code == 422


# ----------------------------------------------------------------------------------------------- the track
async def test_the_track_is_the_deliverys_window_outlet_scoped_and_capped(f: Fleet) -> None:
    r = await f.rider(100)
    before = fixes(3, start=datetime.now(UTC) - timedelta(minutes=20))
    assert (await send(f, r, before)).status_code == 200  # before any delivery: not in the track
    p = await f.order()
    await f.dispatch()
    d = await f.accept_next(r)
    during_batch = fixes(3, start=datetime.now(UTC) + timedelta(seconds=1), step_s=1)
    during = await send(f, r, during_batch)
    assert during.json()["data"]["stored"] == 3
    url = f.url(f"/deliveries/{d['id']}/track")
    resp = await f.app.client.get(url, headers=f.dispatcher.headers)
    assert resp.status_code == 200, resp.text
    track = resp.json()["data"]
    assert track["rider_id"] == r.id and track["truncated"] is False
    assert all(
        datetime.fromisoformat(pt["recorded_at"]) >= datetime.fromisoformat(d["assigned_at"]) for pt in track["points"]
    )
    got = {datetime.fromisoformat(pt["recorded_at"]) for pt in track["points"]}
    sent_during = {datetime.fromisoformat(x["recorded_at"]) for x in during_batch}
    sent_before = {datetime.fromisoformat(x["recorded_at"]) for x in before}
    # every fix sent during the delivery is in the track, none of the 20-minutes-earlier ones. (The rider's first
    # position, sent by the host clock just before the order, may or may not be: the window starts at the DB clock's
    # assigned_at, and the Docker VM clock drifts from the host's by a second or so.)
    assert sent_during <= got and not (sent_before & got), track
    more = await send(
        f,
        r,
        [
            {**x, "recorded_at": (datetime.now(UTC) + timedelta(seconds=10, milliseconds=k)).isoformat()}
            for k, x in enumerate(fixes(9))
        ],
    )
    assert more.json()["data"]["stored"] == 9  # 12+ points now, past RIDER_TRACK_MAX_POINTS = 10
    capped = (await f.app.client.get(url, headers=f.dispatcher.headers)).json()["data"]
    assert (len(capped["points"]), capped["truncated"]) == (10, True)
    elsewhere = await _other_dispatcher(f)  # another outlet's dispatcher: not their delivery
    resp = await f.app.client.get(url.replace(f.outlet, f.shop.other_outlet), headers=elsewhere.headers)
    assert resp.status_code == 404 and p.order_id


async def _other_dispatcher(f: Fleet) -> Any:
    from tests.integration.kitchen_support import staff  # noqa: PLC0415

    return await staff(f.app, "DELIVERY_MANAGER", f.shop.other_outlet)


async def test_the_track_read_touches_only_the_months_of_its_window(f: Fleet) -> None:
    r = await f.rider(100)
    plan = "\n".join(
        row["QUERY PLAN"]
        for row in await db_rows(
            f.app.db,
            "EXPLAIN SELECT recorded_at FROM rider_locations WHERE rider_id = $1::uuid"
            " AND recorded_at >= $2 AND recorded_at <= $3",
            r.id,
            datetime.now(UTC) - timedelta(minutes=30),
            datetime.now(UTC),
        )
    )
    this_month = f"rider_locations_y{month(0):%Y}m{month(0):%m}"
    others = [f"rider_locations_y{month(k):%Y}m{month(k):%m}" for k in (1, 2)]
    assert this_month in plan or "Subplans Removed" in plan
    assert not any(o in plan for o in others), plan  # pruned: future months never scanned


# ----------------------------------------------------------------------------------------------- statement counts
async def test_a_batch_costs_the_same_statements_for_one_fix_and_fifty(f: Fleet) -> None:
    r = await f.rider(100)
    one = await send(f, r, fixes(1))
    fifty = await send(f, r, fixes(50, start=datetime.now(UTC) - timedelta(minutes=10), step_s=2))
    assert one.headers["X-DB-Query-Count"] == fifty.headers["X-DB-Query-Count"] == "5"
    assert uuid.UUID(r.id)
