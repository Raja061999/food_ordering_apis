"""
The wallet ledger on Postgres (6b, ADR 0028): postings and their replay, overdraft and limit refusals, the database's
own rules (append-only rows, balanced entries at COMMIT, CHECK balance >= 0), 50 concurrent debits that never overdraw,
and a Hypothesis property: for any sequence of credits and debits, the stored balance equals the sum of the
customer's lines, never goes below 0, and the whole ledger sums to 0.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.wallet import EntryKind
from app.core.config import Settings
from app.core.db import build_session_factory
from app.core.uow import UnitOfWork
from app.modules.wallet.ledger import InsufficientWalletBalanceError, Ledger, WalletLimitExceededError
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_val
from tests.integration.coupon_support import insert_customers

pytestmark = pytest.mark.db


@dataclass
class Env:
    app: DbApp
    factory: Any
    settings: Settings

    async def post(self, customer: uuid.UUID, amount: int, key: str | None = None, **kw: Any) -> Any:
        kind = EntryKind.ADJUSTMENT if amount > 0 else EntryKind.ORDER_PAYMENT
        async with UnitOfWork(self.factory) as uow:
            posted = await Ledger(uow.session, self.settings).post(
                kind,
                customer,
                amount,
                key=key or f"test:{uuid.uuid4()}",
                reference_type="test",
                reference_id=uuid.uuid4(),
                actor_type="SYSTEM",
                **kw,
            )
            await uow.commit()
        return posted


@pytest.fixture
async def env(db_app: DbApp) -> AsyncIterator[Env]:
    engine = create_async_engine(db_app.db.app_url, pool_size=60, max_overflow=0)
    try:
        yield Env(db_app, build_session_factory(engine), make_settings(DATABASE_URL=db_app.db.app_url))
    finally:
        await engine.dispose()


async def drift(app: DbApp) -> dict[str, int]:
    """Stored vs recounted balances, and the ledger's total (must be 0)."""
    return {
        "accounts_off": await db_val(
            app.db,
            "SELECT count(*) FROM wallet_accounts a WHERE a.kind = 'CUSTOMER' AND a.balance_paise <>"
            " (SELECT coalesce(sum(amount_paise), 0) FROM ledger_lines WHERE account_id = a.id)",
        ),
        "ledger_total": await db_val(app.db, "SELECT coalesce(sum(amount_paise), 0) FROM ledger_lines"),
    }


async def test_post_credit_debit_replay_and_refusals(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    credited = await env.post(cid, 50_000, key="k-credit")
    assert (credited.balance_after_paise, credited.replayed) == (50_000, False)
    again = await env.post(cid, 50_000, key="k-credit")
    assert again.replayed and again.entry_id == credited.entry_id  # the same business event, once
    assert (await env.post(cid, -20_000)).balance_after_paise == 30_000
    with pytest.raises(InsufficientWalletBalanceError):
        await env.post(cid, -30_001)
    with pytest.raises(WalletLimitExceededError):
        await env.post(cid, 70_001, max_balance_paise=100_000)
    async with UnitOfWork(env.factory) as uow:
        assert await Ledger(uow.session, env.settings).balance(cid) == 30_000
        moves = await Ledger(uow.session, env.settings).statement(cid, limit=10)
    assert [m.amount_paise for m in moves] == [-20_000, 50_000]  # newest first, signed for the customer
    assert await drift(env.app) == {"accounts_off": 0, "ledger_total": 0}


async def test_the_database_refuses_to_rewrite_or_unbalance_the_ledger(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    posted = await env.post(cid, 10_000)
    conn = await asyncpg.connect(env.app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        for statement in (
            "UPDATE ledger_lines SET amount_paise = amount_paise + 1",
            "DELETE FROM ledger_lines",
            "UPDATE ledger_entries SET amount_paise = 1",
            "DELETE FROM ledger_entries",
        ):
            with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
                await conn.execute(statement)
        account = await conn.fetchval("SELECT id FROM wallet_accounts WHERE customer_id = $1", cid)
        with pytest.raises(asyncpg.CheckViolationError, match="not balanced"):
            async with conn.transaction():  # one line only: refused at COMMIT by the deferred constraint trigger
                await conn.execute(
                    "INSERT INTO ledger_entries (id, kind, idempotency_key, customer_id, amount_paise, reference_type,"
                    " reference_id, actor_type) VALUES ($1, 'ADJUSTMENT', 'bad', $2, 5, 'test', $1, 'SYSTEM')",
                    entry := uuid.uuid4(),
                    cid,
                )
                await conn.execute(
                    "INSERT INTO ledger_lines (id, entry_id, account_id, amount_paise) VALUES ($1, $2, $3, 5)",
                    uuid.uuid4(),
                    entry,
                    account,
                )
        with pytest.raises(asyncpg.CheckViolationError, match="balance_not_negative"):
            await conn.execute("UPDATE wallet_accounts SET balance_paise = -1 WHERE customer_id = $1", cid)
    finally:
        await conn.close()
    assert await db_val(env.app.db, "SELECT count(*) FROM ledger_entries") == 1 and posted.entry_id


async def test_fifty_concurrent_debits_never_overdraw(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    await env.post(cid, 10 * 1_000)  # room for exactly 10 debits of 1000

    async def debit(i: int) -> str:
        try:
            await env.post(cid, -1_000, key=f"debit-{i}")
            return "ok"
        except InsufficientWalletBalanceError:
            return "insufficient"

    results = await asyncio.gather(*(debit(i) for i in range(50)))
    assert results.count("ok") == 10 and results.count("insufficient") == 40
    assert await db_val(env.app.db, "SELECT balance_paise FROM wallet_accounts WHERE customer_id = $1", cid) == 0
    assert await drift(env.app) == {"accounts_off": 0, "ledger_total": 0}


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.integers(min_value=-30_000, max_value=30_000).filter(bool), min_size=1, max_size=12))
async def test_property_balance_is_the_sum_of_lines_and_never_negative(env: Env, moves: list[int]) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    expected = 0
    for amount in moves:
        try:
            await env.post(cid, amount)
            expected += amount
        except InsufficientWalletBalanceError:
            assert expected + amount < 0  # refused exactly when it would overdraw
        assert expected >= 0
    stored = await db_val(
        env.app.db, "SELECT coalesce(max(balance_paise), 0) FROM wallet_accounts WHERE customer_id = $1", cid
    )
    assert stored == expected
    assert await drift(env.app) == {"accounts_off": 0, "ledger_total": 0}


async def test_twenty_concurrent_posts_with_one_key_move_money_once(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    results = await asyncio.gather(*(env.post(cid, 7_000, key="same-event") for _ in range(20)))
    assert len({r.entry_id for r in results}) == 1  # every caller gets THE entry (the waiters replay it)
    assert sum(not r.replayed for r in results) == 1
    assert await db_val(env.app.db, "SELECT balance_paise FROM wallet_accounts WHERE customer_id = $1", cid) == 7_000
    assert await drift(env.app) == {"accounts_off": 0, "ledger_total": 0}
