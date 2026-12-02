"""
What the DATABASE refuses the APP ROLE on payouts at the bank (Phase 9c-2b-2, migration 0048), with raw SQL on an
app-role connection (DML only: the role the API and the workers run as):
  - a line PAID without the bank's reference, SENDING without a beneficiary, FAILED without a code, PAID / FAILED
    without settled_at -> CHECKs sent_shape / paid_shape / failed_shape;
  - a batch COMPLETED with lines unanswered, or with counts above its lines -> CHECK settled_shape; a COMPLETED
    batch is still four-eyes (never completed with decided_by = created_by);
  - an account flagged failed without a code -> CHECK failure_shape;
  - a FAILED line given back twice -> the unique payout-line index (the 9c-2b-1 guard covers the bank's path too).
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.rider_pay_support import PayFleet, app_role, lines_of, pay_fleet, send

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


async def refused(conn: asyncpg.Connection, match: str, sql: str, *args: Any) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match=match):
        await conn.execute(sql, *args)


async def test_a_line_only_reaches_paid_or_failed_with_the_banks_answer(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000)
    [line] = await lines_of(p.app, batch["id"])
    conn = await app_role(p.app)
    try:
        upd = "UPDATE rider_payout_lines SET {} WHERE id = $1::uuid"
        sent = "sent_at = now()"  # each UPDATE breaks exactly one CHECK
        await refused(conn, "paid_shape", upd.format(f"status = 'PAID', {sent}, settled_at = now()"), line["id"])
        await refused(conn, "paid_shape", upd.format(f"status = 'PAID', {sent}, bank_ref = 'x'"), line["id"])
        await refused(conn, "failed_shape", upd.format("status = 'FAILED', settled_at = now()"), line["id"])
        await refused(
            conn, "sent_shape", upd.format("status = 'SENDING', sent_at = now(), beneficiary_ref = NULL"), line["id"]
        )
    finally:
        await conn.close()


async def test_a_batch_completes_only_with_every_line_answered_and_stays_four_eyes(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000, 30_000)
    conn = await app_role(p.app)
    try:
        upd = "UPDATE rider_payout_batches SET {} WHERE id = $1::uuid"
        await refused(conn, "settled_shape", upd.format("status = 'COMPLETED', completed_at = now()"), batch["id"])
        await refused(conn, "settled_shape", upd.format("paid_count = 3, paid_paise = 50000"), batch["id"])
        await refused(
            conn,
            "four_eyes",
            upd.format(
                "status = 'COMPLETED', completed_at = now(), paid_count = 2, paid_paise = total_paise,"
                " decided_by = created_by"
            ),
            batch["id"],
        )
        await refused(
            conn,
            "failure_shape",
            "UPDATE rider_payout_accounts SET failed_at = now() WHERE rider_id IN"
            " (SELECT rider_id FROM rider_payout_lines WHERE batch_id = $1::uuid)",
            batch["id"],
        )
    finally:
        await conn.close()


async def test_a_failed_line_is_given_back_once(p: PayFleet) -> None:
    batch, (r,) = await p.approved(20_000)
    shut = await p.app.client.post(f"/debug/mock-bank/riders/{r.id}/close-account")
    assert shut.status_code == 200
    await send(p.app, batch["id"])
    [line] = await lines_of(p.app, batch["id"])
    assert line["status"] == "FAILED"
    conn = await app_role(p.app)
    try:
        with pytest.raises(asyncpg.UniqueViolationError, match="uq_rider_earnings_ledger_payout_line"):
            await conn.execute(
                "INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, payout_line_id)"
                " SELECT gen_random_uuid(), r.id, r.home_outlet_id, 'PAYOUT_REVERSAL', $2, $3::uuid FROM riders r"
                " WHERE r.id = $1::uuid",
                r.id,
                line["amount_paise"],
                line["id"],
            )
    finally:
        await conn.close()
