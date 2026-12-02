"""
ONE contract, run against EVERY VirusScanner adapter (MockScanner always; ClamAvScanner when clamd is reachable:
compose profile `scan` locally, the nightly/manual `clamav` CI workflow with REQUIRE_CLAMAV=1).

Why: the mock is what every other test (and CI) relies on. If the mock and ClamAV ever disagree on a verdict, a green
test suite would mean something different from production. This file is the single place that pins them together.
"""

from __future__ import annotations

import os
import socket
from collections.abc import AsyncIterator, Callable

import pytest

from app.core.scanner import EICAR, ClamAvScanner, MockScanner, ScannerUnavailableError, VirusScanner

CLAMAV_HOST = os.environ.get("CLAMAV_HOST", "localhost")
CLAMAV_PORT = int(os.environ.get("CLAMAV_PORT", "53310"))
REQUIRE_CLAMAV = os.environ.get("REQUIRE_CLAMAV") == "1"


def _clamd_reachable() -> bool:
    try:
        with socket.create_connection((CLAMAV_HOST, CLAMAV_PORT), timeout=1):
            return True
    except OSError:
        return False


def _clamav() -> VirusScanner:
    if not _clamd_reachable():
        if REQUIRE_CLAMAV:
            pytest.fail(f"clamd not reachable at {CLAMAV_HOST}:{CLAMAV_PORT} (REQUIRE_CLAMAV=1)")
        pytest.skip("clamd not reachable (docker compose --profile scan up -d clamav)")
    return ClamAvScanner(CLAMAV_HOST, CLAMAV_PORT)


ADAPTERS: dict[str, Callable[[], VirusScanner]] = {"mock": MockScanner, "clamav": _clamav}


@pytest.fixture(params=[pytest.param("mock"), pytest.param("clamav", marks=pytest.mark.scan)])
def scanner(request: pytest.FixtureRequest) -> VirusScanner:
    return ADAPTERS[request.param]()


async def _stream(data: bytes, chunk: int) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk):
        yield data[i : i + chunk]


CASES = [
    # (label, data, infected)
    ("clean text", b"sku,name,price\nA1,Biryani,19900\n", False),
    ("clean binary 5 MB", bytes(range(256)) * 20480, False),
    ("EICAR test file", EICAR, True),
    ("EICAR + CRLF (allowed trailing whitespace)", EICAR + b"\r\n", True),
    ("EICAR + 200 B tail (longer than 128 B)", EICAR + b" " * 200, False),
    ("EICAR after a prefix", b"a,b\n" + EICAR, False),
    ("EICAR embedded in a PDF", b"%PDF-1.7\n" + b"x" * 3000 + EICAR, False),
]


# Every generated combination runs (no permanently skipped cases): 1-byte chunks only for the small inputs, where
# they are cheap; a 5 MB input in 1-byte chunks would be 5 million tiny stream items for no extra coverage.
COMBOS = [
    pytest.param(label, data, infected, chunk, id=f"{chunk}-{label}")
    for label, data, infected in CASES
    for chunk in (1, 7, 64 * 1024)
    if not (chunk == 1 and len(data) > 10_000)
]


@pytest.mark.parametrize(("label", "data", "infected", "chunk"), COMBOS)
async def test_verdict(scanner: VirusScanner, label: str, data: bytes, infected: bool, chunk: int) -> None:
    verdict = await scanner.scan(_stream(data, chunk))
    assert verdict.clean is not infected, f"{scanner.name}: {label}"
    assert (verdict.signature is not None) is infected
    assert verdict.scanner == scanner.name


async def test_unreachable_engine_is_unavailable_never_clean() -> None:
    """Infrastructure failure must surface as ScannerUnavailableError (retryable), never as a clean verdict."""
    with pytest.raises(ScannerUnavailableError):
        await ClamAvScanner("127.0.0.1", 1).scan(_stream(b"anything", 4))
