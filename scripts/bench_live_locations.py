# ruff: noqa: S101, S311, E501, PLR0915 - a benchmark: asserts stop a broken run, random jitter is not crypto, SQL on one line, one linear script
"""
PURPOSE:    9b-2 (PERFORMANCE.md): live location fan-out under load. RIDERS on-duty riders POST /rider/locations
            every INTERVAL_S while SOCKETS dispatcher sockets watch the outlet's map (WS .../riders/stream).
            Reports the ping latency (p50 / p95 / p99), the statements per ping, and the PING -> SCREEN latency
            (device time of the fix -> the frame received; one host clock) plus frames per socket vs. the throttle.
LAYER:      scripts (benchmark; refuses any database but food_verify)
USED BY:    `uv run python scripts/bench_live_locations.py <scratch dir with admin.pw>` (API on :8011, LIVE_ENABLED).
            BENCH_RIDERS / BENCH_SOCKETS / BENCH_DURATION_S split the load across client processes: one Python
            client decoding ~6,000 frames/s is itself the bottleneck (PERFORMANCE.md 9b-2). `ulimit -n 4096` first.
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
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import httpx
import orjson
import websockets

ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
from app.core.security.passwords import PasswordService  # noqa: E402
from tests.conftest import make_settings  # noqa: E402

A = "http://127.0.0.1:8011/api/v1/admin"
WS = "ws://127.0.0.1:8011/api/v1/admin"
ORIGIN = {"Origin": "http://localhost:3001"}
OUT = "01a15787-dab6-7588-8e40-12eb502e4a95"
RIDERS, SOCKETS = int(os.environ.get("BENCH_RIDERS", "100")), int(os.environ.get("BENCH_SOCKETS", "200"))
INTERVAL_S, DURATION_S = 1.0, float(os.environ.get("BENCH_DURATION_S", "60"))


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


async def staff(db: asyncpg.Connection, role: str, email: str, pw: str) -> uuid.UUID:
    admin_id = uuid.uuid4()
    await db.execute(
        "INSERT INTO admin_users (id, email, name, password_hash, status) VALUES ($1, $2, 'Bench', $3, 'ACTIVE')",
        admin_id,
        email,
        pw,
    )
    await db.execute(
        "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) SELECT $1, $2, id, $3 FROM roles WHERE name = $4",
        uuid.uuid4(),
        admin_id,
        uuid.UUID(OUT),
        role,
    )
    return admin_id


async def main() -> None:
    sp = Path(sys.argv[1])
    password = (sp / "admin.pw").read_text().strip()
    dsn = os.environ["MIGRATION_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    assert dsn.rsplit("/", 1)[1] == "food_verify", "bench runs on food_verify only"
    db = await asyncpg.connect(dsn)
    pw = await PasswordService(make_settings()).hash(password)
    tag = random.randint(10_000_000, 99_999_999)
    rider_emails = []
    for n in range(RIDERS):
        email = f"bench9b2-{tag}-r{n}@example.com"
        admin_id = await staff(db, "RIDER", email, pw)
        await db.execute(
            "INSERT INTO riders (id, admin_user_id, home_outlet_id, vehicle, kyc_status, max_active, active_count, on_duty, is_active, version)"
            " VALUES ($1, $2, $3, 'MOTORBIKE', 'VERIFIED', 2, 0, true, true, 1)",
            uuid.uuid4(),
            admin_id,
            uuid.UUID(OUT),
        )
        rider_emails.append(email)
    # LIVE_MAX_PER_SUBJECT (5) sockets per user per process: SOCKETS / 5 dispatchers, 5 screens each
    dispatchers = [f"bench9b2-{tag}-d{n}@example.com" for n in range(SOCKETS // 5)]
    for email in dispatchers:
        await staff(db, "DELIVERY_MANAGER", email, pw)
    await db.close()

    ping_ms: list[float] = []
    counts: list[int] = []
    screen_ms: list[float] = []
    frames_per_socket: list[int] = []
    errors: dict[str, int] = {}
    limits = httpx.Limits(max_connections=RIDERS + 5, max_keepalive_connections=RIDERS + 5)
    async with httpx.AsyncClient(timeout=30, limits=limits) as c:

        async def login(email: str) -> str:
            r = await c.post(f"{A}/auth/login", headers=ORIGIN, json={"email": email, "password": password})
            assert r.status_code == 200, r.text
            return str(r.json()["data"]["tokens"]["access_token"])

        rider_tokens = [await login(e) for e in rider_emails]
        dispatcher_tokens = [await login(e) for e in dispatchers]
        stop = time.monotonic() + DURATION_S

        async def watch(dispatcher_token: str) -> None:
            got = 0
            async with websockets.connect(
                f"{WS}/outlets/{OUT}/riders/stream", additional_headers=ORIGIN, max_queue=None
            ) as ws:
                await ws.send(orjson.dumps({"type": "auth", "token": dispatcher_token}).decode())
                while time.monotonic() < stop + 2:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except TimeoutError:
                        continue
                    now = datetime.now(UTC)
                    f = orjson.loads(raw)
                    if f.get("type") == "event" and f.get("event") == "RiderMoved":
                        got += 1
                        screen_ms.append(
                            (now - datetime.fromisoformat(f["data"]["recorded_at"])).total_seconds() * 1000
                        )
                    elif f.get("type") == "bye":
                        errors["bye:" + f.get("reason", "")] = errors.get("bye:" + f.get("reason", ""), 0) + 1
                        break
            frames_per_socket.append(got)

        async def rider(token: str, k: int) -> None:
            h = {**ORIGIN, "Authorization": f"Bearer {token}"}
            await asyncio.sleep(2 + k * INTERVAL_S / RIDERS)  # sockets first
            nxt = time.monotonic()
            while time.monotonic() < stop:
                fix = {
                    "lat": 12.8230 + random.random() / 100,
                    "lng": 77.4399 + random.random() / 100,
                    "recorded_at": datetime.now(UTC).isoformat(),
                    "speed_kmh": 22,
                }
                t = time.perf_counter()
                resp = await c.post(f"{A}/rider/locations", headers=h, json={"fixes": [fix]})
                ping_ms.append((time.perf_counter() - t) * 1000)
                if resp.status_code == 200:
                    counts.append(int(resp.headers.get("x-db-query-count", 0)))
                else:
                    errors[str(resp.status_code)] = errors.get(str(resp.status_code), 0) + 1
                nxt += INTERVAL_S
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))

        t0 = time.monotonic()
        await asyncio.gather(
            *(watch(dispatcher_tokens[n // 5]) for n in range(SOCKETS)),
            *(rider(t, k) for k, t in enumerate(rider_tokens)),
        )
        took = time.monotonic() - t0
    db = await asyncpg.connect(dsn)  # leave food_verify as found: this run's riders go off duty
    await db.execute(
        "UPDATE riders SET on_duty = false FROM admin_users a WHERE a.id = riders.admin_user_id AND a.email LIKE $1",
        f"bench9b2-{tag}-%",
    )
    await db.close()
    print(
        json.dumps(
            {
                "riders": RIDERS,
                "sockets": SOCKETS,
                "pings": len(ping_ms),
                "pings_per_s": round(len(ping_ms) / (DURATION_S - 2), 1),
                "ping_p50_ms": round(statistics.median(ping_ms), 1) if ping_ms else None,
                "ping_p95_ms": round(pct(ping_ms, 95), 1) if ping_ms else None,
                "ping_p99_ms": round(pct(ping_ms, 99), 1) if ping_ms else None,
                "statements_per_ping": sorted(set(counts)),
                "frames_delivered": len(screen_ms),
                "frames_per_socket_median": statistics.median(frames_per_socket) if frames_per_socket else 0,
                "throttle_ceiling_per_socket": round(RIDERS * (DURATION_S - 2) / 3.0),
                "screen_p50_ms": round(statistics.median(screen_ms), 1) if screen_ms else None,
                "screen_p95_ms": round(pct(screen_ms, 95), 1) if screen_ms else None,
                "screen_p99_ms": round(pct(screen_ms, 99), 1) if screen_ms else None,
                "errors": errors,
                "took_s": round(took, 1),
            }
        )
    )


asyncio.run(main())
