"""
PURPOSE:    Virus scanning behind one interface: VirusScanner (stream in, verdict out), MockScanner (default: flags the
            EICAR test signature), ClamAvScanner (clamd INSTREAM over TCP, compose profile `scan`), and GuardedScanner
            (circuit breaker + timeout around any scanner).
LAYER:      core (infrastructure adapter)
DEPENDS ON: stdlib asyncio, core.resilience, core.config
USED BY:    modules.media.pipeline (BaseUploadPipeline.scan step)

RULE: "could not scan" is NEVER "clean": ScannerUnavailableError is retryable, the file stays PROCESSING, it is
      never READY without a verdict (FAILURE_MODES.md).
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from app.core.config import Settings
from app.core.resilience import CircuitBreaker, CircuitOpenError

# The industry-standard antivirus test string (harmless; every scanner reports it as a virus).
EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


@dataclass(frozen=True, slots=True)
class ScanVerdict:
    """Result of a completed scan."""

    clean: bool
    signature: str | None = None
    scanner: str = ""


class ScannerUnavailableError(Exception):
    """The scanner could not give a verdict (down, timeout, breaker open). Retryable."""


class VirusScanner(Protocol):
    """Consume the whole stream, return a verdict (or raise ScannerUnavailableError)."""

    name: str

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict: ...


class MockScanner:
    """
    Default scanner (dev/test). Mirrors real scanners on the EICAR convention, which ClamAV implements exactly
    (measured): a file is the test virus iff it IS the EICAR string, optionally followed by whitespace, 128 bytes max.
    EICAR embedded inside a PDF, or with a long tail, is clean for ClamAV, so it is clean here too: a test passing on
    the mock then means the same thing in production.
    """

    name = "mock"
    MAX_EICAR_FILE = 128
    TRAILING = b" \t\r\n\x1a"

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict:
        head = b""
        total = 0
        async for chunk in chunks:  # always drain: the pipeline hashes the same stream
            total += len(chunk)
            if len(head) <= self.MAX_EICAR_FILE:
                head += chunk[: self.MAX_EICAR_FILE + 1 - len(head)]
        infected = total <= self.MAX_EICAR_FILE and head.rstrip(self.TRAILING) == EICAR
        return ScanVerdict(
            clean=not infected, signature="Eicar-Test-Signature" if infected else None, scanner=self.name
        )


class ClamAvScanner:
    """
    PATTERN: Adapter (clamd wire protocol -> VirusScanner). `zINSTREAM`: length-prefixed chunks, zero-length chunk to
    finish, reply `stream: OK` or `stream: <signature> FOUND`. Nothing touches disk on our side.
    """

    name = "clamav"
    CHUNK = 64 * 1024

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict:
        try:
            reader, writer = await asyncio.open_connection(self.host, self.port)
        except OSError as exc:
            raise ScannerUnavailableError(f"clamd unreachable: {type(exc).__name__}") from exc
        try:
            writer.write(b"zINSTREAM\0")
            async for chunk in chunks:
                for i in range(0, len(chunk), self.CHUNK):
                    piece = chunk[i : i + self.CHUNK]
                    writer.write(struct.pack(">I", len(piece)) + piece)
                    await writer.drain()  # backpressure: never buffer the file in memory
            writer.write(struct.pack(">I", 0))
            await writer.drain()
            reply = (await reader.readuntil(b"\0")).rstrip(b"\0").decode(errors="replace")
        except (OSError, asyncio.IncompleteReadError) as exc:
            raise ScannerUnavailableError(f"clamd connection failed: {type(exc).__name__}") from exc
        finally:
            writer.close()
        if reply.endswith("OK"):
            return ScanVerdict(clean=True, scanner=self.name)
        if reply.endswith("FOUND"):
            return ScanVerdict(
                clean=False, signature=reply.split(":", 1)[1].removesuffix("FOUND").strip(), scanner=self.name
            )
        raise ScannerUnavailableError(f"clamd error: {reply[:120]}")  # e.g. "INSTREAM size limit exceeded"


class GuardedScanner:
    """Circuit breaker + per-file timeout around a scanner; every failure becomes ScannerUnavailableError."""

    def __init__(self, inner: VirusScanner, breaker: CircuitBreaker, timeout_s: float) -> None:
        self.inner = inner
        self.breaker = breaker
        self.timeout_s = timeout_s
        self.name = inner.name

    async def scan(self, chunks: AsyncIterator[bytes]) -> ScanVerdict:
        try:
            self.breaker.before_call()
        except CircuitOpenError as exc:
            raise ScannerUnavailableError(str(exc)) from exc
        try:
            async with asyncio.timeout(self.timeout_s):
                verdict = await self.inner.scan(chunks)
        except (TimeoutError, ScannerUnavailableError) as exc:
            self.breaker.record_failure()
            raise ScannerUnavailableError(f"{self.name}: {type(exc).__name__}: {exc}") from exc
        self.breaker.record_success()
        return verdict


def build_scanner(settings: Settings) -> GuardedScanner:
    """Factory: the configured scanner, always wrapped in breaker + timeout."""
    inner: VirusScanner = (
        ClamAvScanner(settings.CLAMAV_HOST, settings.CLAMAV_PORT)
        if settings.VIRUS_SCANNER == "clamav"
        else MockScanner()
    )
    breaker = CircuitBreaker(
        f"scanner-{inner.name}",
        failure_threshold=settings.SCANNER_BREAKER_FAILURES,
        reset_after_s=settings.SCANNER_BREAKER_RESET_S,
    )
    return GuardedScanner(inner, breaker, settings.SCANNER_TIMEOUT_S)
