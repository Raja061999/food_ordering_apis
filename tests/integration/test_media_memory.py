"""Streamed-upload fallback keeps memory flat (SPEC 2.9): a REAL uvicorn process receives a 50 MB and then a 200 MB
body and its RSS is sampled while it streams them to S3.

"Flat" = memory does not grow with the file size. The criterion is the DIFFERENCE between the two peaks: buffering
anything proportional to the body would add ~150 MB for the 4x larger file. (Absolute RSS rises by a constant
high-water mark: in-flight parts, aiohttp/botocore copies and allocator caching; measured in-process with
tracemalloc the Python-level peak is ~61 MB for both 50 MB and 200 MB files.)"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from tests.conftest import AUTH_TEST_SETTINGS, ROOT, ScratchDb
from tests.integration.auth_helpers import PASSWORD, seed_admin
from tests.integration.s3_support import s3_settings

pytestmark = [
    pytest.mark.db,
    pytest.mark.s3,
    pytest.mark.slow,
    # Linux only (production + CI). macOS libmalloc keeps freed blocks dirty, so the process footprint grows with
    # traffic although nothing is held (measured: traced Python peak 62 MB for 50 and 200 MB files; on Linux the
    # same pipeline grows +61 MB / +72 MB, on macOS +83 MB / +235 MB). Run it on a Mac via docker:
    # README.md "Linux-only tests".
    pytest.mark.skipif(sys.platform != "linux", reason="RSS semantics are only meaningful on Linux (see docstring)"),
]
MB = 1024 * 1024
FILE_BYTES = 200 * MB
SMALL_BYTES = 50 * MB
MAX_SIZE_DEPENDENT_GROWTH_MB = 40  # buffering would add ~150 MB going from 50 MB to 200 MB
MAX_ABSOLUTE_GROWTH_MB = 160  # constant high-water (see docstring); a buffered 200 MB upload exceeds this


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _rss_mb(pid: int) -> float:
    """Resident set size (Linux /proc VmRSS)."""
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return 0.0


@pytest.fixture
def server(scratch_db: ScratchDb, s3_bucket: str) -> Iterator[tuple[str, int]]:
    port = _free_port()
    env = {
        **os.environ,
        "ENV": "test",
        "DATABASE_URL": scratch_db.app_url,
        "REDIS_URL": os.environ.get("TEST_REDIS_URL", "redis://localhost:56379/15"),
        "ALLOWED_HOSTS": json.dumps(["127.0.0.1", "localhost"]),
        "LOG_FORMAT": "json",
        "LOG_LEVEL": "WARNING",
        **{k: str(v) for k, v in AUTH_TEST_SETTINGS.items()},
        **{k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in s3_settings(s3_bucket).items()},
    }
    proc = subprocess.Popen(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health/live", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None:
                pytest.fail(f"server died: {proc.stderr.read().decode()[-2000:] if proc.stderr else ''}")
            subprocess.run(["sleep", "0.1"], check=False)  # noqa: S607
        yield f"http://127.0.0.1:{port}", proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=10)


async def test_streamed_upload_memory_does_not_grow_with_file_size(
    server: tuple[str, int], scratch_db: ScratchDb
) -> None:
    base, pid = server
    await seed_admin(scratch_db, email="mem@example.com", roles=["SUPER_ADMIN"])
    async with httpx.AsyncClient(base_url=base, timeout=300) as http:
        login = await http.post("/api/v1/admin/auth/login", json={"email": "mem@example.com", "password": PASSWORD})
        assert login.status_code == 200, login.text
        h = {"Authorization": f"Bearer {login.json()['data']['tokens']['access_token']}", "Content-Type": "video/mp4"}

        async def upload(size: int) -> float:
            samples: list[float] = []
            done = asyncio.Event()

            async def sample() -> None:
                while not done.is_set():
                    samples.append(_rss_mb(pid))
                    await asyncio.sleep(0.05)

            sampler = asyncio.create_task(sample())
            resp = await http.post(
                "/api/v1/admin/uploads/stream",
                params={"category": "video", "filename": "v.mp4"},
                headers=h,
                content=_mp4_body(size),
            )
            done.set()
            await sampler
            assert resp.status_code == 201, resp.text
            assert resp.json()["data"]["size_bytes"] == size
            return max(samples)

        baseline = _rss_mb(pid)
        peak_small = await upload(SMALL_BYTES)
        peak_large = await upload(FILE_BYTES)
    print(  # noqa: T201 - the measurement is the evidence (run with -s)
        f"\nRSS baseline {baseline:.0f} MB | peak after {SMALL_BYTES // MB} MB upload {peak_small:.0f} MB | "
        f"peak after {FILE_BYTES // MB} MB upload {peak_large:.0f} MB"
    )
    assert peak_large - peak_small < MAX_SIZE_DEPENDENT_GROWTH_MB  # flat: 4x the file, (almost) no extra memory
    assert peak_large - baseline < MAX_ABSOLUTE_GROWTH_MB  # and bounded well below the file size


async def _mp4_body(size: int) -> AsyncIterator[bytes]:
    chunk = os.urandom(256 * 1024)  # reuse one random chunk: the CLIENT's memory is not what we measure
    yield b"\x00\x00\x00\x18ftypmp42" + chunk[12:]
    for _ in range(size // len(chunk) - 1):
        yield chunk
