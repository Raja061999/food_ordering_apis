"""
Menu crossings that only the shared recipe resolution can see (Phase 8c-3b, ADR 0039):
  - a COMBO's threshold is the SUM of its components' needs for a shared ingredient: a move crossing 300 g (100 + 200)
    but neither 100 nor 200 must bump;
  - a batch passing its use-by date has no write; the expiry job bumps every outlet where a batch with stock reached
    EXPIRED, so the cache is corrected before its TTL.
"""

from __future__ import annotations

import uuid

import pytest

from app.modules.inventory.expiry_watch import run_expiry_watch
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_val
from tests.integration.checkout_support import ready_shop
from tests.integration.inventory_support import adjust, item, recipe
from tests.integration.overlay_support import cached, fresh, same, versions, warm
from tests.integration.test_sold_out import combo_of

pytestmark = pytest.mark.db


@pytest.fixture
async def capp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


async def test_a_combo_threshold_is_the_sum_of_its_components(capp: DbApp) -> None:
    s = await ready_shop(capp)
    chicken = await item(capp, s.root, "CHICKEN")
    await recipe(capp, s.root, s.biryani_small, (chicken, 100))
    await recipe(capp, s.root, s.biryani_large, (chicken, 200))
    feast = await combo_of(capp, s, (s.biryani_small, 1), (s.biryani_large, 1))  # needs 300 g together
    await adjust(capp, s.root, s.outlet, chicken, 350)
    await warm(capp, s.outlet)
    _, o = await versions(capp, s.outlet)
    await adjust(capp, s.root, s.outlet, chicken, -100)  # 350 -> 250: crosses only the combo's 300
    assert (await versions(capp, s.outlet))[1] == o + 1
    now = await fresh(capp, s.outlet)
    assert feast in now.sold_variants and s.biryani_large not in now.sold_variants
    assert same(await warm(capp, s.outlet), now)


async def test_the_expiry_job_bumps_where_a_batch_with_stock_expired(capp: DbApp) -> None:
    s = await ready_shop(capp)
    chicken = await item(capp, s.root, "CHICKEN")
    await recipe(capp, s.root, s.biryani_small, (chicken, 100))
    await adjust(capp, s.root, s.outlet, chicken, 100)
    before = await warm(capp, s.outlet)
    assert s.biryani_small not in before.sold_variants
    # midnight passed for the only batch: no write did that, so nothing bumped yet (the TTL alone would bound it)
    await db_val(
        capp.db,
        "UPDATE inventory_batches SET expires_on = current_date - 400 WHERE outlet_id = $1 AND item_id = $2",
        uuid.UUID(s.outlet),
        uuid.UUID(chicken),
    )
    assert not same(await cached(capp, s.outlet), await fresh(capp, s.outlet))  # stale until bumped or expired
    _, o = await versions(capp, s.outlet)
    await run_expiry_watch(capp.container.session_factory, make_settings(DATABASE_URL=capp.db.app_url))
    assert (await versions(capp, s.outlet))[1] == o + 1
    assert await cached(capp, s.outlet) is None  # the stale entry is unreachable now
    assert s.biryani_small in (await warm(capp, s.outlet)).sold_variants


async def test_the_bump_runs_only_once_the_write_is_visible_to_others(capp: DbApp) -> None:
    """After COMMIT, never before: at the moment of the bump, ANOTHER connection must already see the sale (else a
    reader in between would cache the old state under the new version)."""
    s = await ready_shop(capp)
    chicken = await item(capp, s.root, "CHICKEN")
    await recipe(capp, s.root, s.biryani_small, (chicken, 100))
    await adjust(capp, s.root, s.outlet, chicken, 100)
    seen: list[bool] = []
    bumper = capp.container.session_factory.kw["info"]["overlay_bumper"]

    async def check() -> None:
        seen.append(s.biryani_small in (await fresh(capp, s.outlet)).sold_variants)

    bumper.before_bump = check
    try:
        await adjust(capp, s.root, s.outlet, chicken, -100)  # crosses 100 -> 0: one bump
    finally:
        bumper.before_bump = None
    assert seen == [True]
