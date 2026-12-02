"""3b-2 building blocks: circuit breaker, scanners (EICAR across chunks, clamd INSTREAM protocol against a fake clamd,
guarded scanner), outbox writer trace headers, image processing through a REAL process pool (exceptions must pickle)."""

from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import AsyncIterator

import pytest
from opentelemetry.sdk.trace import TracerProvider

from app.common.static_data.upload_states import RejectReason
from app.core.resilience import CircuitBreaker
from app.core.scanner import ClamAvScanner, GuardedScanner, ScannerUnavailableError, ScanVerdict
from app.messaging.outbox import OutboxEvent, OutboxMessage, write_outbox_events
from app.modules.media.imaging import ImageProcessor, ImageRejectedError


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


def _state(breaker: CircuitBreaker) -> str:
    """Read through a function: mypy would otherwise narrow the `state` property after the first comparison."""
    return breaker.state.value


def test_breaker_opens_half_opens_and_closes() -> None:
    b = CircuitBreaker("x", failure_threshold=2, reset_after_s=0.05)
    b.record_failure()
    assert _state(b) == "closed"
    b.record_failure()
    assert _state(b) == "open"
    with pytest.raises(Exception, match="circuit open"):
        b.before_call()
    time.sleep(0.06)
    assert _state(b) == "half_open"
    b.before_call()  # the trial call is allowed
    b.record_failure()  # trial failed -> open again at once
    assert _state(b) == "open"
    time.sleep(0.06)
    b.record_success()
    assert _state(b) == "closed" and b.failures == 0


# The MockScanner / ClamAV verdict contract lives in tests/contract/test_virus_scanner_contract.py.


async def _fake_clamd(reply: bytes, received: list[bytes]) -> tuple[asyncio.Server, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert await reader.readexactly(10) == b"zINSTREAM\0"
        while True:
            size = struct.unpack(">I", await reader.readexactly(4))[0]
            if size == 0:
                break
            received.append(await reader.readexactly(size))
        writer.write(reply)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize(
    ("reply", "clean", "signature"),
    [(b"stream: OK\0", True, None), (b"stream: Eicar-Test-Signature FOUND\0", False, "Eicar-Test-Signature")],
)
async def test_clamav_instream_protocol(reply: bytes, clean: bool, signature: str | None) -> None:
    received: list[bytes] = []
    server, port = await _fake_clamd(reply, received)
    async with server:
        verdict = await ClamAvScanner("127.0.0.1", port).scan(_chunks(b"a" * 70_000, b"b" * 10))
    assert (verdict.clean, verdict.signature) == (clean, signature)
    assert b"".join(received) == b"a" * 70_000 + b"b" * 10 and max(map(len, received)) <= ClamAvScanner.CHUNK


async def test_clamav_errors_are_unavailable_not_clean() -> None:
    received: list[bytes] = []
    server, port = await _fake_clamd(b"INSTREAM size limit exceeded. ERROR\0", received)
    async with server:
        with pytest.raises(ScannerUnavailableError):
            await ClamAvScanner("127.0.0.1", port).scan(_chunks(b"x"))
    with pytest.raises(ScannerUnavailableError):
        await ClamAvScanner("127.0.0.1", 1).scan(_chunks(b"x"))  # nothing listens


class _Slow:
    name = "slow"

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict:
        await asyncio.sleep(5)
        return ScanVerdict(clean=True)


async def test_guarded_scanner_timeout_counts_and_breaker_fails_fast() -> None:
    breaker = CircuitBreaker("g", failure_threshold=1, reset_after_s=60)
    guarded = GuardedScanner(_Slow(), breaker, timeout_s=0.05)
    with pytest.raises(ScannerUnavailableError, match="TimeoutError"):
        await guarded.scan(_chunks(b"x"))
    started = time.monotonic()
    with pytest.raises(ScannerUnavailableError, match="circuit open"):
        await guarded.scan(_chunks(b"x"))
    assert time.monotonic() - started < 0.05  # open breaker: no waiting on a dead dependency


class _Session:
    def __init__(self) -> None:
        self.added: list[OutboxEvent] = []

    def add(self, row: OutboxEvent) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


async def test_outbox_writer_captures_the_active_trace() -> None:
    tracer = TracerProvider().get_tracer("t")
    session = _Session()
    with tracer.start_as_current_span("POST /uploads/{id}/complete") as span:
        msg = OutboxMessage(topic="t", event_type="E", aggregate_type="a", aggregate_id="1", payload={"k": 1})
        await write_outbox_events(session, [msg])  # type: ignore[arg-type]
        trace_id = format(span.get_span_context().trace_id, "032x")
    row = session.added[0]
    assert row.id == msg.event_id and row.headers["traceparent"].split("-")[1] == trace_id
    with pytest.raises(TypeError):
        await write_outbox_events(session, [{"not": "a message"}])  # type: ignore[arg-type]


async def test_image_rejections_cross_the_process_pool() -> None:
    processor = ImageProcessor(1, 1_000_000, timeout_s=20)
    try:
        with pytest.raises(ImageRejectedError) as corrupt:
            await processor.derivatives(b"\x89PNG\r\n\x1a\n" + b"junk" * 100)
        assert corrupt.value.code == RejectReason.CORRUPT_IMAGE
        # the pool survived the exception and still works
        with pytest.raises(ImageRejectedError):
            await processor.derivatives(b"not an image at all")
    finally:
        processor.close()
