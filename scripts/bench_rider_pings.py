# ruff: noqa: S101, S311, E501 - a benchmark: asserts stop a broken run, random jitter is not crypto, SQL on one line
"""
PURPOSE:    9b-1 (PERFORMANCE.md): rider ping ingest under load. RIDERS on-duty riders (seeded staff + profiles) each
            POST /rider/locations every INTERVAL_S with a batch of 1-5 fixes for DURATION_S: ~RIDERS / INTERVAL_S
            requests per second. Reports p50 / p95 / p99, statements per request, fixes stored, the history size.
LAYER:      scripts (benchmark; refuses any database but food_verify)
USED BY:    `uv run python scripts/bench_rider_pings.py <scratch dir with admin.pw>` (API on :8011)
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import httpx

ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
from app.core.security.passwords import PasswordService  # noqa: E402
from tests.conftest import make_settings  # noqa: E402

A = "http://127.0.0.1:8011/api/v1/admin"
ORIGIN = {"Origin": "http://localhost:3001"}
OUT = "01a15787-dab6-7588-8e40-12eb502e4a95"
RIDERS, INTERVAL_S, DURATION_S = 100, 1.0, 60.0


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


async def main() -> None:
    sp = Path(sys.argv[1])
    password = (sp / "admin.pw").read_text().strip()
    dsn = os.environ["MIGRATION_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    assert dsn.rsplit("/", 1)[1] == "food_verify", "bench runs on food_verify only"
    db = await asyncpg.connect(dsn)
    pw = await PasswordService(make_settings()).hash(password)
    tag = random.randint(10_000_000, 99_999_999)
    emails = []
    for n in range(RIDERS):
        admin_id, email = uuid.uuid4(), f"bench9b-{tag}-{n}@example.com"
        await db.execute(
            "INSERT INTO admin_users (id, email, name, password_hash, status) VALUES ($1, $2, 'Bench rider', $3, 'ACTIVE')",
            admin_id,
            email,
            pw,
        )
        await db.execute(
            "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) SELECT $1, $2, id, $3 FROM roles WHERE name = 'RIDER'",
            uuid.uuid4(),
            admin_id,
            uuid.UUID(OUT),
        )
        await db.execute(
            "INSERT INTO riders (id, admin_user_id, home_outlet_id, vehicle, kyc_status, max_active, active_count, on_duty, is_active, version)"
            " VALUES ($1, $2, $3, 'MOTORBIKE', 'VERIFIED', 2, 0, true, true, 1)",
            uuid.uuid4(),
            admin_id,
            uuid.UUID(OUT),
        )
        emails.append(email)
    before = await db.fetchval("SELECT count(*) FROM rider_locations")
    lat_ms: list[float] = []
    counts: list[int] = []
    errors: dict[str, int] = {}
    stored = [0]
    limits = httpx.Limits(max_connections=RIDERS + 5, max_keepalive_connections=RIDERS + 5)
    async with httpx.AsyncClient(timeout=30, limits=limits) as c:
        headers = []
        for email in emails:
            r = await c.post(f"{A}/auth/login", headers=ORIGIN, json={"email": email, "password": password})
            assert r.status_code == 200, r.text
            headers.append({**ORIGIN, "Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"})
        stop = time.monotonic() + DURATION_S

        async def rider(h: dict[str, str], k: int) -> None:
            await asyncio.sleep(k * INTERVAL_S / RIDERS)
            nxt = time.monotonic()
            while time.monotonic() < stop:
                now = datetime.now(UTC)
                n = random.randint(1, 5)
                batch = [
                    {
                        "lat": 12.8230 + random.random() / 100,
                        "lng": 77.4399 + random.random() / 100,
                        "recorded_at": (now - timedelta(milliseconds=200 * (n - i))).isoformat(),
                        "speed_kmh": 22,
                    }
                    for i in range(n)
                ]
                t = time.perf_counter()
                resp = await c.post(f"{A}/rider/locations", headers=h, json={"fixes": batch})
                lat_ms.append((time.perf_counter() - t) * 1000)
                if resp.status_code == 200:
                    counts.append(int(resp.headers.get("x-db-query-count", 0)))
                    stored[0] += resp.json()["data"]["stored"]
                else:
                    errors[str(resp.status_code)] = errors.get(str(resp.status_code), 0) + 1
                nxt += INTERVAL_S
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))

        t0 = time.monotonic()
        await asyncio.gather(*(rider(h, k) for k, h in enumerate(headers)))
        took = time.monotonic() - t0
    after = await db.fetchval("SELECT count(*) FROM rider_locations")
    await db.close()
    out = {
        "riders": RIDERS,
        "requests": len(lat_ms),
        "req_per_s": round(len(lat_ms) / took, 1),
        "fixes_stored": stored[0],
        "fixes_per_s": round(stored[0] / took, 1),
        "history_rows_added": after - before,
        "p50_ms": round(statistics.median(lat_ms), 1),
        "p95_ms": round(pct(lat_ms, 95), 1),
        "p99_ms": round(pct(lat_ms, 99), 1),
        "statements_per_request": sorted(set(counts)),
        "errors": errors,
    }
    print(json.dumps(out))


asyncio.run(main())
