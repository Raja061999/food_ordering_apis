# ruff: noqa: S101, S311, PLR0915, E501 - a benchmark: asserts stop a broken run, random picks are not crypto, the
# load loop is one readable function, and the SQL strings stay greppable on one line
"""
PURPOSE:    8c-3b (PERFORMANCE.md): the menu overlay under load, fresh (flag off) vs cached (mode "on").
LAYER:      scripts (benchmark; refuses any database but food_verify)
USED BY:    `uv run python scripts/bench_menu_overlay.py <scratch dir with admin.pw> <TAG> [off|on]`

menu overlay under load (API :8011 on food_verify, one uvicorn process).

Setup (fresh per run, tag in argv): 40 ingredients, 200 variants (the outlet's first product pages) get a 2-3 line
recipe, stock rows + 20 batches per ingredient (usable / expired / empty mixed; on_hand = the batches' sum).
Load for DURATION s: 50 closed-loop menu readers (GET products, limit 50, the pages holding those variants) while
buyers place COD orders at SALES_PER_S (add 1 tracked dish -> GET /cart -> checkout) and an admin restocks one
ingredient every RESTOCK_EVERY_S. pg_stat_statements is reset before the load; DB statements / s and the overlay
statement's mean time come from it. Password from a mode-600 file; refuses any DB but food_verify."""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import httpx

ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
from app.core.security.passwords import PasswordService  # noqa: E402
from tests.conftest import make_settings  # noqa: E402

A = "http://127.0.0.1:8011"
ORIGIN = {"Origin": "http://localhost:3001"}
OUT = "01a15787-dab6-7588-8e40-12eb502e4a95"  # Seed Kitchen 1
LAT, LNG = 12.82299, 77.43985
SP = Path(sys.argv[1])
TAG = sys.argv[2]
MODE = sys.argv[3] if len(sys.argv) > 3 else "off"
PASSWORD = (SP / "admin.pw").read_text().strip()
ADM, API = f"{A}/api/v1/admin", f"{A}/api/v1/customer"
READERS, DURATION, SALES_PER_S, RESTOCK_EVERY_S, BUYERS = 50, 60.0, 2.0, 5.0, 12
TRACKED, ITEMS = 200, 40


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))] if xs else float("nan")


async def register(c: httpx.AsyncClient, phone: str) -> dict[str, str]:
    assert (await c.post(f"{API}/auth/register", json={"phone": phone, "name": "Bench Buyer"})).status_code == 202
    body = (await c.get(f"{A}/debug/otp-mailbox", params={"destination": phone, "channel": "sms"})).json()["data"][
        "body"
    ]
    otp = re.search(r"\b(\d{6})\b", body)[1]  # type: ignore[index]
    tok = (await c.post(f"{API}/auth/register/verify", json={"phone": phone, "code": otp})).json()["data"][
        "access_token"
    ]
    h = {"Authorization": f"Bearer {tok}"}
    addr = {
        "label": "Home",
        "line1": "Bench 8c-3b",
        "city": "Bengaluru",
        "pincode": "560100",
        "state_code": "29",
        "lat": LAT,
        "lng": LNG,
    }
    assert (await c.post(f"{API}/addresses", headers=h, json=addr)).status_code == 201
    return h


async def pages(c: httpx.AsyncClient) -> tuple[list[str | None], list[str]]:
    """The cursors of the first pages that together hold >= TRACKED simple variants, and those variant ids."""
    cursors: list[str | None] = [None]
    variants: list[str] = []
    while True:
        cur = cursors[-1]
        r = await c.get(f"{API}/outlets/{OUT}/products", params={"limit": 50, **({"cursor": cur} if cur else {})})
        body = r.json()
        for p in body["data"]["items"]:
            if p.get("type", "product") != "combo" and p["is_available"]:
                variants += [v["id"] for v in p["variants"] if v["is_available"]]
        if len(variants) >= TRACKED or body["meta"]["next_cursor"] is None:
            return cursors, variants[:TRACKED]
        cursors.append(body["meta"]["next_cursor"])


async def setup(db: asyncpg.Connection, variants: list[str]) -> list[uuid.UUID]:
    items = [uuid.uuid4() for _ in range(ITEMS)]
    rnd = random.Random(TAG)
    async with db.transaction():
        await db.executemany(
            "INSERT INTO inventory_items (id, code, name, unit, deduction_rule, version) VALUES ($1, $2, $3, 'g', 'FEFO', 1)",
            [(i, f"{TAG}-{n}", f"Bench {TAG} {n}") for n, i in enumerate(items)],
        )
        vids = [uuid.UUID(v) for v in variants]
        await db.execute("DELETE FROM recipe_lines WHERE variant_id = ANY($1)", vids)
        lines = []
        for v in vids:
            for i in rnd.sample(items, rnd.choice((2, 3))):
                lines.append((v, i, rnd.choice((50, 80, 100, 120, 150, 200, 250, 300))))
        await db.executemany("INSERT INTO recipe_lines (variant_id, item_id, qty) VALUES ($1, $2, $3)", lines)
        stock, batches = [], []
        for n, i in enumerate(items):
            usable = rnd.randint(600, 4000) if n % 4 else rnd.randint(100, 400)  # a quarter near the threshold
            parts = [usable // 10] * 9 + [usable - 9 * (usable // 10)]
            for k, q in enumerate(parts):
                batches.append((uuid.uuid4(), i, q, q, k + 2))
            for k in range(10):  # 5 expired (still on hand), 5 empty
                q = 200 if k < 5 else 0
                batches.append((uuid.uuid4(), i, 200, q, -(k + 1)))
            stock.append((uuid.uuid4(), i, usable + 5 * 200))
        await db.executemany(
            "INSERT INTO inventory_stock (id, outlet_id, item_id, on_hand, reserved, reorder_level, low_alerted, version)"
            " VALUES ($1, $2, $3, $4, 0, 0, false, 1)",
            [(s, uuid.UUID(OUT), i, q) for s, i, q in stock],
        )
        await db.executemany(
            "INSERT INTO inventory_batches (id, outlet_id, item_id, source, qty_received, qty_remaining, expires_on)"
            " VALUES ($1, $2, $3, 'ADJUSTMENT', $4, $5, current_date + $6::int)",
            [(b, uuid.UUID(OUT), i, r, q, d) for b, i, r, q, d in batches],
        )
    await db.execute("ANALYZE inventory_batches; ANALYZE recipe_lines; ANALYZE inventory_stock")
    return items


async def main() -> None:
    dsn = os.environ["MIGRATION_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    assert dsn.rsplit("/", 1)[1] == "food_verify", "bench runs on food_verify only"
    db = await asyncpg.connect(dsn)
    sfx = random.randint(10_000_000, 99_999_999)
    email = f"bench8c3b-{sfx}@example.com"
    pw = await PasswordService(make_settings()).hash(PASSWORD)
    admin_id = uuid.uuid4()
    await db.execute(
        "INSERT INTO admin_users (id, email, name, password_hash, status) VALUES ($1, $2, 'Bench', $3, 'ACTIVE')",
        admin_id,
        email,
        pw,
    )
    await db.execute(
        "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) SELECT $1, $2, id, NULL FROM roles WHERE name = 'ADMIN'",
        uuid.uuid4(),
        admin_id,
    )
    limits = httpx.Limits(max_connections=READERS + BUYERS + 5, max_keepalive_connections=READERS + BUYERS + 5)
    transport = httpx.AsyncHTTPTransport(retries=2, limits=limits)
    async with httpx.AsyncClient(timeout=30, transport=transport) as c:
        _send = c.send

        async def send(
            request: httpx.Request, **kw: Any
        ) -> httpx.Response:  # a keep-alive connection uvicorn closed after 5 s idle: retry once
            try:
                return await _send(request, **kw)
            except (httpx.ReadError, httpx.RemoteProtocolError):
                errors["client_retry"] = errors.get("client_retry", 0) + 1
                return await _send(request, **kw)

        c.send = send  # type: ignore[method-assign]
        errors: dict[str, int] = {}
        r = await c.post(f"{ADM}/auth/login", headers=ORIGIN, json={"email": email, "password": PASSWORD})
        ho = {**ORIGIN, "Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
        if MODE.startswith("on"):
            flags = f"{ADM}/feature-flags"
            key = "menu.stock_overlay_cache"
            await c.post(flags, headers=ho, json={"key": key, "reason": "bench 8c-3b"})
            cur = (await c.get(f"{flags}/{key}", headers=ho)).json()["data"]
            r = await c.patch(
                f"{flags}/{key}",
                headers=ho,
                json={
                    "version": cur["version"],
                    "reason": "bench on",
                    "enabled": True,
                    "rules": [{"type": "allowlist", "subject_ids": [OUT]}],
                },
            )
            assert r.status_code == 200, r.text
            await asyncio.sleep(3)  # other processes: pub/sub + FLAG_POLL_INTERVAL_S
        cursors, variants = await pages(c)
        items = await setup(db, variants)
        buyers = [await register(c, f"+919{(sfx * 100 + k) % 10**9:09d}") for k in range(BUYERS)]
        for cur in cursors:  # warm the catalog cache
            await c.get(f"{API}/outlets/{OUT}/products", params={"limit": 50, **({"cursor": cur} if cur else {})})
        import redis.asyncio as aioredis  # noqa: PLC0415

        rds = aioredis.from_url(os.environ.get("REDIS_URL", "redis://localhost:56379/0"))
        vkey = f"dev:menu:overlay:v:outlet:{OUT}"
        await rds.incr("dev:menu:overlay:v:global")  # the setup wrote recipes / stock by SQL: bump as an edit would
        v0 = int(await rds.get(vkey) or 0)
        await db.execute("SELECT pg_stat_statements_reset()")
        stop = time.monotonic() + DURATION
        lat: list[float] = []
        xcache: dict[str, int] = {}
        qcount = [0]
        sales: dict[str, int] = {}

        async def reader() -> None:
            while time.monotonic() < stop:
                cur = random.choice(cursors)
                t = time.perf_counter()
                resp = await c.get(
                    f"{API}/outlets/{OUT}/products", params={"limit": 50, **({"cursor": cur} if cur else {})}
                )
                lat.append((time.perf_counter() - t) * 1000)
                qcount[0] += int(resp.headers.get("x-db-query-count", 0))
                if resp.status_code != 200:
                    errors[str(resp.status_code)] = errors.get(str(resp.status_code), 0) + 1
                xcache[resp.headers.get("x-cache", "?")] = xcache.get(resp.headers.get("x-cache", "?"), 0) + 1
                ov = "overlay " + resp.headers.get("x-overlay", "FRESH(off)")
                xcache[ov] = xcache.get(ov, 0) + 1

        async def buyer(h: dict[str, str], offset: float) -> None:
            await asyncio.sleep(offset)
            period = BUYERS / SALES_PER_S
            nxt = time.monotonic()
            while time.monotonic() < stop:
                for _ in range(2):  # two dishes: above the minimum order
                    add = await c.post(
                        f"{API}/cart/items",
                        headers=h,
                        json={"outlet_id": OUT, "variant_id": random.choice(variants), "qty": 1},
                    )
                    if add.status_code != 200:
                        break
                if add.status_code == 200:
                    shown = (await c.get(f"{API}/cart", headers=h)).json()["data"]["pricing"]["pricing_hash"]
                    co = await c.post(
                        f"{API}/checkout",
                        headers={**h, "Idempotency-Key": str(uuid.uuid4())},
                        json={"payment_method": "COD", "pricing_hash": shown},
                    )
                    key = (
                        str(co.status_code)
                        if co.status_code == 201
                        else f"{co.status_code} {co.json()['errors'][0]['code']}"
                    )
                    if co.status_code != 201:
                        await c.delete(f"{API}/cart", headers=h)
                else:
                    key = f"add {add.status_code}"
                sales[key] = sales.get(key, 0) + 1
                nxt += period
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))

        async def restock() -> None:
            while time.monotonic() < stop:
                await asyncio.sleep(RESTOCK_EVERY_S)
                item = random.choice(items)
                r2 = await c.post(
                    f"{ADM}/outlets/{OUT}/inventory/stock/{item}/adjustments",
                    headers=ho,
                    json={"delta": 400, "reason": "bench restock"},
                )
                sales[f"restock {r2.status_code}"] = sales.get(f"restock {r2.status_code}", 0) + 1

        t0 = time.monotonic()
        await asyncio.gather(
            *(reader() for _ in range(READERS)), *(buyer(h, k / SALES_PER_S) for k, h in enumerate(buyers)), restock()
        )
        took = time.monotonic() - t0
        bumps = int(await rds.get(vkey) or 0) - v0
        await rds.aclose()
        stats = await db.fetch(
            "SELECT query, calls, total_exec_time, mean_exec_time FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid"
            " WHERE d.datname = 'food_verify' AND s.toplevel ORDER BY total_exec_time DESC"
        )
        total_calls = sum(s["calls"] for s in stats)
        ov = [s for s in stats if "variant_portions" in s["query"] and "outlet_timings" in s["query"]]
        hold = [s for s in stats if "stock_shortage" in s["query"]]
        nested = await db.fetchval(
            "SELECT sum(calls) FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = 'food_verify' AND NOT s.toplevel"
        )
        out = {
            "mode": MODE,
            "duration_s": round(took, 1),
            "readers": READERS,
            "menu_requests": len(lat),
            "menu_rps": round(len(lat) / took, 1),
            "menu_p50_ms": round(statistics.median(lat), 1),
            "menu_p95_ms": round(pct(lat, 95), 1),
            "menu_p99_ms": round(pct(lat, 99), 1),
            "x_cache": xcache,
            "errors": errors,
            "sales": sales,
            "overlay_bumps": bumps,
            "overlay_bumps_per_min": round(bumps / took * 60, 1),
            "db_statements_per_s": round(total_calls / took, 1),
            "nested_statements_per_s": round(int(nested or 0) / took, 1),
            "db_statements_per_menu_request": round(qcount[0] / max(1, len(lat)), 2),
            "overlay_calls": sum(s["calls"] for s in ov),
            "overlay_mean_ms": round(sum(s["total_exec_time"] for s in ov) / max(1, sum(s["calls"] for s in ov)), 2),
            "overlay_share_of_db_time": round(
                sum(s["total_exec_time"] for s in ov) / max(1e-9, sum(s["total_exec_time"] for s in stats)), 3
            ),
            "hold_check_mean_ms": round(
                sum(s["total_exec_time"] for s in hold) / max(1, sum(s["calls"] for s in hold)), 3
            ),
            "top": [(s["query"][:70].replace("\n", " "), s["calls"], round(s["mean_exec_time"], 2)) for s in stats[:6]],
        }
        print(json.dumps(out, indent=1))
        (SP / f"bench_{TAG}.json").write_text(json.dumps(out, indent=1))
    await db.close()


asyncio.run(main())
