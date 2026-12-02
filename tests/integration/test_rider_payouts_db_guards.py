"""
What the DATABASE refuses the APP ROLE on rider payouts (Phase 9c-2b-1, migration 0047), with raw SQL on an
app-role connection (DML only: the role the API runs as):
  - a batch approved by its drafter -> CHECK four_eyes; a second DRAFT for one outlet -> the partial unique index;
  - a second PAYOUT (or a second PAYOUT_REVERSAL) for one line -> unique violation; a positive PAYOUT, a negative
    PAYOUT_REVERSAL, a PAYOUT without a line, a PAYOUT with no actor -> CHECKs;
  - the pay period of a new ledger row is the rider's, whatever the INSERT says (the trigger stamps it);
  - PAYOUT rows are append-only like every ledger row;
  - a payout account set by its own rider, or with a malformed IFSC / last 4 -> CHECKs.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.rider_pay_support import PayFleet, app_role, pay_fleet

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


async def drafted(p: PayFleet) -> tuple[dict[str, Any], dict[str, Any]]:
    """A DRAFT batch of one rider (20,000): (batch, its line row)."""
    r = await p.c.f.rider(100)
    await p.credit(r, 20_000)
    await p.payable(r)
    resp = await p.draft()
    assert resp.status_code == 201, resp.text
    batch = resp.json()["data"]
    [line] = await db_rows(
        p.app.db, "SELECT id, rider_id, amount_paise FROM rider_payout_lines WHERE batch_id = $1::uuid", batch["id"]
    )
    return batch, dict(line)


LEDGER = (
    "INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, payout_line_id, actor_id,"
    " pay_period) SELECT gen_random_uuid(), r.id, r.home_outlet_id, $2, $3, $4, $5, $6 FROM riders r WHERE r.id = $1"
)


async def test_the_app_role_cannot_approve_its_own_draft_or_open_a_second_one(p: PayFleet) -> None:
    batch, _ = await drafted(p)
    conn = await app_role(p.app)
    try:
        with pytest.raises(asyncpg.CheckViolationError, match="four_eyes"):
            await conn.execute(
                "UPDATE rider_payout_batches SET status = 'APPROVED', decided_by = created_by, decided_at = now()"
                " WHERE id = $1::uuid",
                batch["id"],
            )
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_rider_payout_batches_outlet_draft"):
            await conn.execute(
                "INSERT INTO rider_payout_batches (id, outlet_id, status, created_by, expires_at)"
                " SELECT gen_random_uuid(), outlet_id, 'DRAFT', created_by, now() FROM rider_payout_batches"
                " WHERE id = $1::uuid",
                batch["id"],
            )
    finally:
        await conn.close()


async def test_a_line_takes_the_money_once_gives_it_back_once_and_the_signs_are_fixed(p: PayFleet) -> None:
    _, line = await drafted(p)
    rid, lid, amt, actor = line["rider_id"], line["id"], line["amount_paise"], p.c.manager.admin_id
    conn = await app_role(p.app)
    try:
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_rider_earnings_ledger_payout_line"):
            await conn.execute(LEDGER, rid, "PAYOUT", -amt, lid, actor, 1)
        with pytest.raises(asyncpg.CheckViolationError, match="payout_amount"):
            await conn.execute(LEDGER, rid, "PAYOUT_REVERSAL", -amt, lid, actor, 1)
        with pytest.raises(asyncpg.CheckViolationError, match="payout_shape"):
            await conn.execute(LEDGER, rid, "PAYOUT", -amt, None, actor, 1)
        with pytest.raises(asyncpg.CheckViolationError, match="actor_unless_earning"):
            await conn.execute(LEDGER, rid, "ADJUSTMENT", 5, None, None, 1)
        await conn.execute(LEDGER, rid, "PAYOUT_REVERSAL", amt, lid, None, 1)  # the expiry job's shape: no actor
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_rider_earnings_ledger_payout_line"):
            await conn.execute(LEDGER, rid, "PAYOUT_REVERSAL", amt, lid, None, 1)
        # append-only: payout rows cannot be edited away either
        with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
            await conn.execute("DELETE FROM rider_earnings_ledger WHERE payout_line_id = $1", lid)
    finally:
        await conn.close()


async def test_the_period_of_a_new_ledger_row_is_always_the_riders(p: PayFleet) -> None:
    _, line = await drafted(p)  # the rider is now in period 2
    conn = await app_role(p.app)
    try:
        # the INSERT says period 1 (the closed one): the trigger writes the rider's, 2
        await conn.execute(LEDGER, line["rider_id"], "PAYOUT_REVERSAL", line["amount_paise"], line["id"], None, 1)
        stamped = await conn.fetchval(
            "SELECT pay_period FROM rider_earnings_ledger WHERE payout_line_id = $1 AND kind = 'PAYOUT_REVERSAL'",
            line["id"],
        )
        assert stamped == 2
    finally:
        await conn.close()
    periods = await db_rows(
        p.app.db,
        "SELECT kind, pay_period FROM rider_earnings_ledger WHERE rider_id = $1 ORDER BY created_at, id",
        line["rider_id"],
    )
    assert [(x["kind"], x["pay_period"]) for x in periods] == [
        ("ADJUSTMENT", 1),
        ("PAYOUT", 1),
        ("PAYOUT_REVERSAL", 2),
    ]


async def test_a_rider_never_sets_their_own_account_and_no_full_number_fits_in_it(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    conn = await app_role(p.app)
    sql = (
        "INSERT INTO rider_payout_accounts (rider_id, rider_admin_user_id, holder_name, ifsc, last4, changed_by)"
        " SELECT id, admin_user_id, 'Test Rider', $2, $3, $4 FROM riders WHERE id = $1::uuid"
    )
    rider_user = await db_val(p.app.db, "SELECT admin_user_id FROM riders WHERE id = $1::uuid", r.id)
    try:
        with pytest.raises(asyncpg.CheckViolationError, match="not_the_rider"):
            await conn.execute(sql, r.id, "HDFC0001234", "6789", rider_user)
        with pytest.raises(asyncpg.CheckViolationError, match="ifsc_format"):
            await conn.execute(sql, r.id, "hdfc0001234", "6789", p.c.manager.admin_id)
        with pytest.raises((asyncpg.CheckViolationError, asyncpg.StringDataRightTruncationError)):
            await conn.execute(sql, r.id, "HDFC0001234", "000123456789", p.c.manager.admin_id)  # a full number
        await conn.execute(sql, r.id, "HDFC0001234", "6789", p.c.manager.admin_id)
    finally:
        await conn.close()
