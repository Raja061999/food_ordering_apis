"""DB profiler: fingerprinting, masking, per-request counters, slow-query and N+1 warnings."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from app.core.context import RequestContext, reset_request_context, set_request_context
from app.core.db import build_engine
from app.core.db_profiler import DbProfiler, fingerprint, mask_params
from tests.conftest import make_settings


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM t WHERE id = $1", "SELECT * FROM t WHERE id = ?"),
        ("SELECT * FROM t WHERE id = 42", "SELECT * FROM t WHERE id = ?"),
        ("SELECT * FROM t WHERE name = 'bob''s'", "SELECT * FROM t WHERE name = ?"),
        ("SELECT * FROM t WHERE id IN ($1, $2, $3)", "SELECT * FROM t WHERE id IN (?+)"),
        ("SELECT a::text FROM t WHERE x = :x", "SELECT a::text FROM t WHERE x = ?"),
        ("SELECT  1 -- comment\n FROM   t", "SELECT ? FROM t"),
        ("SELECT col1, t2.c FROM t2", "SELECT col1, t2.c FROM t2"),
    ],
)
def test_fingerprint_normalizes_literals_and_params(sql: str, expected: str) -> None:
    assert fingerprint(sql) == expected


def test_mask_params_hides_strings() -> None:
    assert mask_params({"email": "a@b.c", "id": 5, "x": None}, False) == {
        "email": "<str:5>",
        "id": 5,
        "x": None,
    }
    # floats are masked too (5a-1): money is integer paise, a float bound to SQL is a coordinate (PII)
    assert mask_params(("secret", 12.9735), False) == ["<str:6>", "<float>"]
    assert mask_params([(1,), (2,)], True) == "<executemany rows=2>"


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = build_engine(make_settings())
    yield eng
    await eng.dispose()


async def test_counts_queries_and_flags_n_plus_one_once(engine: AsyncEngine) -> None:
    profiler = DbProfiler(make_settings(DB_N_PLUS_ONE_THRESHOLD=3, DB_SLOW_MS=10_000))
    profiler.attach(engine.sync_engine)
    profiler.attach(engine.sync_engine)  # idempotent: must not double count

    ctx = RequestContext(request_id="r-12345678")
    token = set_request_context(ctx)
    try:
        with capture_logs() as logs:
            async with engine.connect() as conn:
                for i in range(6):
                    await conn.execute(text("SELECT :i"), {"i": i})
                await conn.execute(text("SELECT 'other'"))
    finally:
        reset_request_context(token)

    assert ctx.db.query_count == 7
    assert ctx.db.total_ms > 0
    warnings = [e for e in logs if e["event"] == "db.possible_n_plus_one"]
    assert len(warnings) == 1  # fired when crossing N, not on every later repeat
    assert warnings[0]["fingerprint"] == "SELECT ?"
    assert ctx.db.n_plus_one_suspects == [warnings[0]["fingerprint_id"]]


async def test_slow_query_warning(engine: AsyncEngine) -> None:
    DbProfiler(make_settings(DB_SLOW_MS=0)).attach(engine.sync_engine)
    with capture_logs() as logs:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    slow = [e for e in logs if e["event"] == "db.slow_query"]
    assert len(slow) == 1
    assert slow[0]["log_level"] == "warning"


async def test_queries_outside_request_do_not_fail(engine: AsyncEngine) -> None:
    DbProfiler(make_settings()).attach(engine.sync_engine)
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar() == 1
