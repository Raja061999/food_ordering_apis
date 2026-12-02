"""
A modify killed with SIGKILL (5c, G8): a REAL process runs the modify of a coupon order (revision + lines + order row +
coupon use adjusted + key + outbox) and is `kill -9`ed right before or right after its COMMIT. The order, its lines,
the coupon use and the revisions are all-or-nothing (before: all old, the same key then applies it once; after: all
new), and the order verifier finds nothing wrong either way.
"""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.modules.orders.maintenance import verify_orders
from tests.conftest import DbApp
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import ORDERS, ready_shop
from tests.integration.order_change_support import as_uuid, body, key, place, preview

pytestmark = pytest.mark.db


async def state(app: DbApp) -> dict[str, Any]:
    order = (
        await db_rows(app.db, "SELECT version, payable_paise, item_discount_paise, modification_count FROM orders")
    )[0]
    return {
        "order": tuple(order.values()),
        "lines": [
            tuple(r.values()) for r in await db_rows(app.db, "SELECT variant_id, qty FROM order_items ORDER BY line_no")
        ],
        "use": tuple((await db_rows(app.db, "SELECT state, item_discount_paise FROM coupon_redemptions"))[0].values()),
        "revisions": await db_val(app.db, "SELECT count(*) FROM order_revisions"),
        "keys": await db_val(app.db, "SELECT count(*) FROM idempotency_keys WHERE scope = 'order'"),
        "events": await db_val(app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderModified'"),
    }


@pytest.mark.parametrize("mode", ["before", "after"])
async def test_sigkill_mid_modify_is_all_or_nothing(db_app: DbApp, tmp_path: Path, mode: str) -> None:
    shop = await ready_shop(db_app)
    p = await place(db_app, "+919876543201", (shop.biryani_small, 1), shop=shop, coupon="TENOFF")
    wanted = [(shop.biryani_small, 1), (shop.cola, 2)]
    shown = (await preview(db_app, p, wanted)).json()["data"]
    old = await state(db_app)
    idem = key("crash")
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "customer_id": str(p.buyer.customer_id),
                "order_id": p.order_id,
                "key": idem,
                "body": body(wanted, p.address_id, 1, expected_pricing_hash=shown["pricing_hash"]),
            }
        )
    )
    marker = tmp_path / "marker"
    worker = subprocess.Popen(  # noqa: S603, ASYNC220 - a REAL process we can SIGKILL; fixed argv
        [
            sys.executable,
            "-m",
            "tests.integration.modify_crash_worker",
            db_app.db.app_url,
            str(request),
            str(marker),
            mode,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert worker.poll() is None, "the worker exited before reaching the kill point"
            assert time.monotonic() < deadline, "the worker never reached the kill point"
            await asyncio.sleep(0.05)
        assert marker.read_text() == mode
        worker.send_signal(signal.SIGKILL)  # kill -9: no rollback, no cleanup, the connection just drops
        assert worker.wait(timeout=10) == -signal.SIGKILL
    finally:
        if worker.poll() is None:
            worker.kill()
    await asyncio.sleep(0.2)  # Postgres notices the dropped connection and rolls its transaction back

    after = await state(db_app)
    if mode == "before":
        assert after == old  # NOTHING of the modify exists: order, lines, coupon use, revision, key, event
        retry = await db_app.client.post(  # the client retries with the SAME key: applied exactly once now
            f"{ORDERS}/{p.order_id}/modify",
            headers={**p.buyer.headers, "Idempotency-Key": idem},
            json=json.loads(request.read_text())["body"],
        )
        assert retry.status_code == 200, retry.text
        after = await state(db_app)
    assert after["order"][0] == 2 and after["order"][3] == 1 and after["revisions"] == 1  # ALL of it, once
    assert after["lines"] == [(as_uuid(shop.biryani_small), 1), (as_uuid(shop.cola), 2)]
    assert after["use"] == ("REDEEMED", after["order"][2]) and after["keys"] == 1 and after["events"] == 1
    engine = create_async_engine(db_app.db.app_url)
    try:
        async with build_session_factory(engine)() as session:
            assert await verify_orders(session, [as_uuid(p.order_id)]) == []
    finally:
        await engine.dispose()
