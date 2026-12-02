"""
PURPOSE:    Clock-skew preflight (5c Part 0): compare the HOST clock with the clocks the tests depend on and fail fast
            above a threshold (default 60 s). After a laptop sleeps, Docker Desktop's VM clock can drift; SeaweedFS
            then refuses signed S3 requests (`RequestTimeTooSkewed`), and DB-clock logic (saga deadlines, payment
            expiry, coupon windows) sees a different "now" than the test. Fix: restart Docker Desktop.
LAYER:      scripts (dev tooling) + a pytest session-start check (tests/conftest.py, when REQUIRE_DB=1)
DEPENDS ON: asyncpg, httpx; optionally the docker CLI (VM clock)
USED BY:    `uv run python scripts/clock_skew.py` (exit 1 when skewed); tests/conftest.py::pytest_sessionstart

Measured: Postgres `now()`, the S3 server's HTTP `Date` header (1 s resolution), and with --docker the Docker VM
(`docker run alpine date`, corrected for container start time by taking the midpoint).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import time
from email.utils import parsedate_to_datetime

import asyncpg
import httpx

THRESHOLD_S = 60.0


async def postgres_skew(dsn: str) -> float:
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"), timeout=5)
    try:
        before = time.time()
        theirs = float(await conn.fetchval("SELECT extract(epoch FROM clock_timestamp())"))
        return theirs - (before + time.time()) / 2
    finally:
        await conn.close()


def s3_skew(url: str) -> float:
    before = time.time()
    resp = httpx.head(url, timeout=5)
    after = time.time()
    header = resp.headers.get("date")
    if header is None:
        raise RuntimeError(f"{url} sent no Date header")
    return parsedate_to_datetime(header).timestamp() - (before + after) / 2


def docker_vm_skew() -> float:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("docker not found")
    before = time.time()
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [docker, "run", "--rm", "alpine:3.20", "date", "-u", "+%s"], capture_output=True, text=True, check=True
    )
    after = time.time()
    return float(out.stdout.strip()) - (before + after) / 2


def measure(*, postgres_dsn: str | None, s3_url: str | None, docker: bool = False) -> dict[str, float]:
    """Seconds each clock is AHEAD of the host (negative = behind)."""
    skews: dict[str, float] = {}
    if postgres_dsn:
        skews["postgres"] = asyncio.run(postgres_skew(postgres_dsn))
    if s3_url:
        skews["s3"] = s3_skew(s3_url)
    if docker:
        skews["docker_vm"] = docker_vm_skew()
    return skews


def problems(skews: dict[str, float], threshold: float = THRESHOLD_S) -> list[str]:
    return [f"{name} clock is {skew:+.1f} s off the host" for name, skew in skews.items() if abs(skew) > threshold]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--postgres", default=os.environ.get("MIGRATION_DATABASE_URL") or os.environ.get("DATABASE_URL")
    )
    parser.add_argument("--s3", default=os.environ.get("TEST_S3_ENDPOINT_URL", "http://localhost:58333"))
    parser.add_argument("--docker", action="store_true", help="also measure the Docker VM (docker run alpine date)")
    parser.add_argument("--threshold", type=float, default=THRESHOLD_S)
    args = parser.parse_args()
    skews = measure(postgres_dsn=args.postgres, s3_url=args.s3, docker=args.docker)
    for name, skew in skews.items():
        print(f"{name:10} {skew:+7.2f} s")
    bad = problems(skews, args.threshold)
    if bad:
        print("CLOCK SKEW: " + "; ".join(bad) + ". Restart Docker Desktop (its VM clock drifts after sleep).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
