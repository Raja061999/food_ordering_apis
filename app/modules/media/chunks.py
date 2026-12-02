"""
PURPOSE:    ChunkIterator: turns a byte stream of arbitrary chunk sizes into fixed-size multipart parts, and the
            part plan (number, size) for presigned uploads.
LAYER:      modules / media (pure)
DEPENDS ON: common.static_data.upload_rules
USED BY:    modules.media.facade (streamed fallback, presigned part plan), tests/unit/test_media_units.py
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

from app.common.static_data.upload_rules import PART_SIZE_BYTES, part_plan


class SizeLimitExceededError(Exception):
    """The stream delivered more bytes than allowed."""


@dataclass(frozen=True, slots=True)
class Part:
    """One part to upload: S3 part number (1-based) and its bytes."""

    number: int
    data: bytes


class ChunkIterator:
    """
    PATTERN: Iterator. Async iterator over the multipart PARTS of a stream (and a sync iterator over the part plan),
        hiding buffering, part numbering and the byte budget from the upload loop.

    WHY: request bodies arrive in small, irregular chunks (64 KB typical); S3 needs parts of >= 5 MiB except the
        last. Buffering exactly one part at a time keeps memory flat (one part + the parts in flight), whatever the
        file size, and the byte counter rejects oversize streams as soon as they cross the limit, not at the end.

    HOW TO EXTEND: other sources (a server-side cursor export, a CSV generator) can be wrapped the same way:
        `async for part in ChunkIterator(source, max_bytes=...)`.

    USED BY: FileUploadFacade.stream_upload (server-streamed fallback), FileUploadFacade.init (part plan).
    """

    def __init__(self, source: AsyncIterator[bytes], *, max_bytes: int, part_size: int = PART_SIZE_BYTES) -> None:
        self.source = source
        self.max_bytes = max_bytes
        self.part_size = part_size
        self.total = 0

    def __aiter__(self) -> AsyncIterator[Part]:
        return self._parts()

    async def _parts(self) -> AsyncIterator[Part]:
        buffer = bytearray()
        number = 0
        async for chunk in self.source:
            if not chunk:
                continue
            self.total += len(chunk)
            if self.total > self.max_bytes:
                raise SizeLimitExceededError
            buffer += chunk
            while len(buffer) >= self.part_size:
                number += 1
                with memoryview(buffer) as view:  # ONE copy (a bytearray slice would copy twice)
                    data = bytes(view[: self.part_size])
                del buffer[: self.part_size]
                yield Part(number, data)
                del data
        if buffer or number == 0:
            yield Part(number + 1, bytes(buffer))

    @staticmethod
    def plan(size: int, part_size: int = PART_SIZE_BYTES) -> Iterator[tuple[int, int]]:
        """(part_number, size) for a presigned upload of `size` bytes."""
        yield from part_plan(size, part_size)
