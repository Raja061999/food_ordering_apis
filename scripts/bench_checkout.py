"""
PURPOSE:    Checkout benchmark against a REAL running stack (Phase 5b-2): N customers (registered through the API, one
            address, 2 lines each) check out with concurrency C. Reports p50 / p95 / p99 / max latency and throughput of
            POST /checkout, and for ONLINE also "pay -> order placed" (mock provider -> outbox -> Kafka -> payments
            worker -> saga), polled through GET /checkout/{saga_id}.
LAYER:      scripts (benchmark)
DEPENDS ON: httpx, asyncpg (picks orderable variants), a running API + outbox publisher + payments worker
USED BY:    `uv run python scripts/bench_checkout.py --base http://127.0.0.1:8011 --customers 200 --concurrency 20
            --method ONLINE` (numbers go to docs/PERFORMANCE.md and FLAGSHIP_FLOWS.md)

RULE: refuses ENV=prod. Run the API with RATE_LIMIT_ENABLED=false (one client IP drives every customer) and on a
      verification database (it registers customers). k6 / locust with CI thresholds: Phase 12.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import secrets
import statistics
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx

from app.core.config import Environment, Settings


@dataclass
class Result:
    latencies_ms: list[float] = field(default_factory=list)
    statuses: dict[int, int] = field(default_factory=dict)
    placed_ms: list[float] = field(default_factory=list)


def _expect(resp: httpx.Response, status: int) -> None:
    if resp.status_code != status:
        raise SystemExit(
            f"setup failed: {resp.request.method} {resp.request.url.path} -> {resp.status_code} {resp.text}"
        )


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1))))
    return ordered[k]


async def variants(dsn: str, outlet: uuid.UUID, n: int) -> list[str]:
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows = await conn.fetch(
            "SELECT pv.id FROM product_variants pv JOIN products p ON p.id = pv.product_id"
            " JOIN categories c ON c.id = p.category_id"
            " LEFT JOIN outlet_variant_overrides o ON o.variant_id = pv.id AND o.outlet_id = $1"
            " WHERE pv.is_active AND p.status = 'PUBLISHED' AND p.deleted_at IS NULL AND c.is_active"
            " AND p.kind = 'SIMPLE' AND coalesce(o.is_available, true) ORDER BY pv.id LIMIT $2",
            outlet,
            n,
        )
        return [str(r["id"]) for r in rows]
    finally:
        await conn.close()


async def customer(
    c: httpx.AsyncClient, base: str, phone: str, outlet: str, lines: list[str], at: tuple[float, float]
) -> tuple[dict[str, str], str]:
    api = f"{base}/api/v1/customer"
    _expect(await c.post(f"{api}/auth/register", json={"phone": phone, "name": "Bench"}), 202)
    body = (await c.get(f"{base}/debug/otp-mailbox", params={"destination": phone, "channel": "sms"})).json()
    code = re.search(r"\b(\d{6})\b", body["data"]["body"])[1]  # type: ignore[index]
    tokens = (await c.post(f"{api}/auth/register/verify", json={"phone": phone, "code": code})).json()["data"]
    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    addr = {
        "label": "Home",
        "line1": "Bench",
        "city": "Bengaluru",
        "pincode": "560100",
        "state_code": "29",
        "lat": at[0],
        "lng": at[1],
    }
    _expect(await c.post(f"{api}/addresses", headers=h, json=addr), 201)
    for v in lines:
        _expect(
            await c.post(f"{api}/cart/items", headers=h, json={"outlet_id": outlet, "variant_id": v, "qty": 1}), 200
        )
    shown = (await c.get(f"{api}/cart", headers=h)).json()["data"]["pricing"]["pricing_hash"]
    return h, str(shown)


async def main(args: argparse.Namespace) -> None:
    settings = Settings()
    if settings.ENV is Environment.PROD:
        raise SystemExit("error: bench_checkout.py refuses to run with ENV=prod")
    dsn = (settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL).get_secret_value()
    pool = await variants(dsn, uuid.UUID(args.outlet), 40)
    api = f"{args.base}/api/v1/customer"
    limits = httpx.Limits(max_connections=args.concurrency * 2, max_keepalive_connections=args.concurrency * 2)
    async with httpx.AsyncClient(timeout=60, limits=limits) as c:
        prefix = f"+917{secrets.randbelow(1_000_000):06d}"  # + a 3-digit index = a valid 13-character number
        people = []
        sem = asyncio.Semaphore(args.concurrency)

        async def setup(i: int) -> None:
            async with sem:
                lines = [pool[(2 * i) % len(pool)], pool[(2 * i + 1) % len(pool)]]
                people.append(
                    await customer(c, args.base, f"{prefix}{i:03d}", args.outlet, lines, (args.lat, args.lng))
                )

        await asyncio.gather(*(setup(i) for i in range(args.customers)))
        result = Result()
        pending: list[tuple[dict[str, str], str, str]] = []

        async def checkout(h: dict[str, str], shown: str) -> None:
            async with sem:
                started = time.perf_counter()
                r = await c.post(
                    f"{api}/checkout",
                    headers={**h, "Idempotency-Key": f"bench-{uuid.uuid4().hex}"},
                    json={"payment_method": args.method, "pricing_hash": shown},
                )
                result.latencies_ms.append((time.perf_counter() - started) * 1000)
                result.statuses[r.status_code] = result.statuses.get(r.status_code, 0) + 1
                if r.status_code == 202:
                    data: Any = r.json()["data"]
                    pending.append((h, data["saga_id"], data["payment"]["pay_url"].rsplit("/", 1)[-1]))

        wall = time.perf_counter()
        await asyncio.gather(*(checkout(h, s) for h, s in people))
        wall = time.perf_counter() - wall

        async def pay_and_wait(h: dict[str, str], saga: str, ref: str) -> None:
            async with sem:
                started = time.perf_counter()
                await c.post(f"{args.base}/debug/mock-gateway/intents/{ref}/succeed")
                while time.perf_counter() - started < 60:
                    state = (await c.get(f"{api}/checkout/{saga}", headers=h)).json()["data"]["state"]
                    if state in ("COMPLETED", "FAILED"):
                        break
                    await asyncio.sleep(0.05)
                result.placed_ms.append((time.perf_counter() - started) * 1000)

        if pending and args.pay:
            await asyncio.gather(*(pay_and_wait(*p) for p in pending))

    lat = result.latencies_ms
    print(
        f"| {args.method} | {args.customers} | {args.concurrency} | {pct(lat, 50):.0f} | {pct(lat, 95):.0f} |"
        f" {pct(lat, 99):.0f} | {max(lat):.0f} | {len(lat) / wall:.1f} | {result.statuses} |"
    )
    if result.placed_ms:
        p = result.placed_ms
        print(
            f"pay -> order placed: p50 {pct(p, 50):.0f} ms, p95 {pct(p, 95):.0f} ms, p99 {pct(p, 99):.0f} ms,"
            f" mean {statistics.mean(p):.0f} ms over {len(p)}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://127.0.0.1:8011")
    parser.add_argument("--outlet", default="01a15787-dab6-7588-8e40-12eb502e4a95", help="an open outlet (food_verify)")
    parser.add_argument("--lat", type=float, default=12.82299)
    parser.add_argument("--lng", type=float, default=77.43985)
    parser.add_argument("--customers", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--method", choices=["COD", "ONLINE"], default="COD")
    parser.add_argument("--pay", action="store_true", help="ONLINE: pay every intent and time pay -> order placed")
    asyncio.run(main(parser.parse_args()))
