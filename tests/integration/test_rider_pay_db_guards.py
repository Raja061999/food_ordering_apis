"""
What the DATABASE refuses the APP ROLE on rider pay (Phase 9c-2a, migration 0046), with raw SQL on an app-role
connection (DML only: the role the API runs as), not the owner the other tests use:
  - UPDATE / DELETE on rider_earnings_ledger and rider_rate_cards -> the append-only trigger (restrict_violation);
    TRUNCATE -> no privilege, and even GRANTed TRUNCATE -> the no-truncate trigger (the cash ledger: 9c-1's tests);
  - rider_earnings_pending is mutable on purpose (a priced row is deleted);
  - a variance RESOLUTION by the cashier who counted it, or by the rider -> the four-eyes trigger; past the shortfall
    -> refused; a second CONFIRM of an overage -> refused;
  - two simultaneous resolutions of one variance TAKE TURNS on the variance row the trigger locks (the second waits
    for the first to commit, then sees what is left) even with no application lock at all;
  - one EARNING per delivery: a second EARNING row for the same delivery -> unique_violation;
  - an adjustment decided by its requester -> CHECK four_eyes;
  - a rider's earnings balance below zero, or deducted above earned -> CHECKs earnings_non_negative /
    deducted_within_earned (the app checks first, so only a raw write reaches them: the mutation check that dropped
    earnings_non_negative found no test failing). A negative earned_period always breaks deducted_within_earned too.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.rider_pay_support import PayFleet, app_role, consume_delivery_events, pay_fleet

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


RESOLUTION = (
    "INSERT INTO rider_cash_ledger (id, rider_id, outlet_id, kind, amount_paise, shortfall_paise, related_id,"
    " resolution, actor_id) VALUES (gen_random_uuid(), $1, $2, 'RESOLUTION', 0, $3, $4::uuid, $5, $6)"
)


async def variance_row(p: PayFleet, short: int) -> tuple[str, dict[str, Any]]:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)
    await p.c.open_shift(p.c.cashier)
    variance = str((await p.short_settle(r, short))["variance_id"])
    [row] = await db_rows(
        p.app.db, "SELECT rider_id, outlet_id, actor_id FROM rider_cash_ledger WHERE id = $1::uuid", variance
    )
    return variance, dict(row)


async def test_the_app_role_cannot_edit_or_truncate_the_pay_ledgers_or_the_rate_cards(p: PayFleet) -> None:
    variance, _ = await variance_row(p, 100)
    conn = await app_role(p.app)
    try:
        for table in ("rider_earnings_ledger", "rider_rate_cards"):
            for sql in (f"UPDATE {table} SET created_at = created_at", f"DELETE FROM {table}"):  # noqa: S608 - constants
                with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
                    await conn.execute(sql)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(f"TRUNCATE {table}")
        app_user = await conn.fetchval("SELECT current_user")
        grant = f'TRUNCATE ON rider_earnings_ledger, rider_rate_cards TO "{app_user}"'
        await db_rows(p.app.db, f"GRANT {grant}")
        try:  # even WITH the privilege, the trigger refuses anyone but the owner
            for table in ("rider_earnings_ledger", "rider_rate_cards"):
                with pytest.raises(asyncpg.RestrictViolationError, match="cannot be truncated"):
                    await conn.execute(f"TRUNCATE {table} CASCADE")
        finally:
            await db_rows(p.app.db, f"REVOKE {grant.replace(' TO ', ' FROM ')}")
        # the waiting room is mutable on purpose: priced rows are deleted
        assert await conn.execute("DELETE FROM rider_earnings_pending") == "DELETE 0"
    finally:
        await conn.close()
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_ledger") == 1
    assert variance


async def test_the_app_role_cannot_resolve_a_variance_without_four_eyes_or_past_its_shortfall(p: PayFleet) -> None:
    variance, row = await variance_row(p, 1_000)
    rider_user = await db_val(p.app.db, "SELECT admin_user_id FROM riders WHERE id = $1", row["rider_id"])
    conn = await app_role(p.app)
    try:
        args = (row["rider_id"], row["outlet_id"])
        with pytest.raises(asyncpg.CheckViolationError, match="four eyes"):
            await conn.execute(RESOLUTION, *args, -1_000, variance, "WAIVE", row["actor_id"])  # the counting cashier
        with pytest.raises(asyncpg.CheckViolationError, match="four eyes"):
            await conn.execute(RESOLUTION, *args, -1_000, variance, "WAIVE", rider_user)  # the rider
        with pytest.raises(asyncpg.CheckViolationError, match="past its"):
            await conn.execute(RESOLUTION, *args, -1_001, variance, "WAIVE", p.c.manager.admin_id)
        with pytest.raises(asyncpg.CheckViolationError, match="CONFIRM closes an overage"):
            await conn.execute(RESOLUTION, *args, 0, variance, "CONFIRM", p.c.manager.admin_id)
    finally:
        await conn.close()


async def test_two_simultaneous_resolutions_of_one_variance_take_turns_on_the_variance_row(p: PayFleet) -> None:
    variance, row = await variance_row(p, 1_000)
    args = (row["rider_id"], row["outlet_id"])
    a, b = await app_role(p.app), await app_role(p.app)
    try:
        first = a.transaction()
        await first.start()
        await a.execute(RESOLUTION, *args, -700, variance, "WAIVE", p.c.manager.admin_id)  # holds the variance row
        second = asyncio.create_task(b.execute(RESOLUTION, *args, -700, variance, "WAIVE", p.manager2.admin_id))
        await asyncio.sleep(0.5)
        assert not second.done()  # waiting for the first one's lock on the variance row
        waiting = await db_val(p.app.db, "SELECT count(*) FROM pg_locks WHERE NOT granted")
        assert waiting >= 1  # a lock request is queued behind the first transaction
        await first.commit()
        with pytest.raises(asyncpg.CheckViolationError, match="past its"):  # it saw the 700 already resolved
            await second
        await b.execute(RESOLUTION, *args, -300, variance, "WAIVE", p.manager2.admin_id)  # exactly what is left
    finally:
        await a.close()
        await b.close()
    left = await db_val(
        p.app.db,
        "SELECT v.shortfall_paise + coalesce(sum(r.shortfall_paise), 0) FROM rider_cash_ledger v"
        " LEFT JOIN rider_cash_ledger r ON r.related_id = v.id AND r.kind = 'RESOLUTION'"
        " WHERE v.id = $1::uuid GROUP BY v.id",
        variance,
    )
    assert left == 0


async def test_a_delivery_is_paid_once_and_an_adjustment_is_never_decided_by_its_requester(p: PayFleet) -> None:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100)
    _, d = await p.c.delivered(r)
    await consume_delivery_events(p.app)
    conn = await app_role(p.app)
    try:
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_rider_earnings_ledger_delivery_kind"):
            await conn.execute(
                "INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, delivery_id,"
                " rate_card_id, straight_m, breakdown) SELECT gen_random_uuid(), rider_id, outlet_id, 'EARNING', 1,"
                " delivery_id, rate_card_id, straight_m, breakdown FROM rider_earnings_ledger"
                " WHERE delivery_id = $1::uuid",
                d["id"],
            )
        adj = (await p.request_adjustment(p.c.manager, r, "EARNINGS", 500)).json()["data"]
        with pytest.raises(asyncpg.CheckViolationError, match="four_eyes"):
            await conn.execute(
                "UPDATE rider_adjustments SET status = 'APPROVED', decided_by = requested_by, decided_at = now()"
                " WHERE id = $1::uuid",
                adj["id"],
            )
    finally:
        await conn.close()


async def test_a_riders_pay_figures_never_go_below_zero(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    conn = await app_role(p.app)
    try:
        upd = "UPDATE riders SET {} WHERE id = $1::uuid"
        for match, change in (
            ("earnings_non_negative", "earnings_balance_paise = -1"),
            ("deducted_within_earned", "deducted_period_paise = earned_period_paise + 1"),
        ):
            with pytest.raises(asyncpg.CheckViolationError, match=match):
                await conn.execute(upd.format(change), r.id)
    finally:
        await conn.close()
