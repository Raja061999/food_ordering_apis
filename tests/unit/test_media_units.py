"""Media pure logic: state machine, ChunkIterator (parts + byte budget), part plan, magic-byte sniffing, filename
sanitizing, per-surface/category validation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from app.common.static_data.upload_rules import MB, UploadCategory, part_plan, sniff_matches
from app.common.static_data.upload_states import TERMINAL_STATES, FileUploadState
from app.core.surfaces import Surface
from app.modules.auth.principal import Principal
from app.modules.media.chunks import ChunkIterator, SizeLimitExceededError
from app.modules.media.facade import FileUploadFacade, UploadNotAllowedError, sanitize_filename
from app.modules.media.models import FileUpload
from app.modules.media.states import UploadNotReadyError, UploadStateConflictError, state_of
from tests.conftest import make_settings

S = FileUploadState


def _upload(state: FileUploadState) -> FileUpload:
    return FileUpload(state=state)


def test_state_machine() -> None:
    up = _upload(S.INITIATED)
    state_of(up).require_parts()
    state_of(up).move(up, S.UPLOADED)
    assert up.state == S.UPLOADED and not state_of(up).usable  # assembled, but not scanned yet
    with pytest.raises(UploadNotReadyError):
        state_of(up).require_usable()
    with pytest.raises(UploadStateConflictError):
        state_of(up).require_parts()  # no more parts after completion
    with pytest.raises(UploadStateConflictError):
        state_of(up).move(up, S.ABORTED)  # cannot abort a finished upload
    with pytest.raises(UploadStateConflictError):
        state_of(up).move(up, S.READY)  # READY only via PROCESSING
    state_of(up).move(up, S.PROCESSING)
    for illegal in (S.UPLOADED, S.INITIATED, S.ABORTED, S.EXPIRED):
        with pytest.raises(UploadStateConflictError):
            state_of(up).move(up, illegal)
    state_of(up).move(up, S.READY)
    assert state_of(up).usable
    for terminal in TERMINAL_STATES:
        t = _upload(terminal)
        assert not state_of(t).usable or terminal == S.READY
        for target in S:
            if target == S.PURGED and terminal in (S.READY, S.FAILED):
                continue  # 9c-3: the ONLY way out of a finished upload is the retention purge (objects exist)
            with pytest.raises(UploadStateConflictError):
                state_of(t).move(t, target)
    for purgeable in (S.READY, S.FAILED):
        t = _upload(purgeable)
        state_of(t).move(t, S.PURGED)
        assert t.state == S.PURGED and not state_of(t).usable
    with pytest.raises(UploadStateConflictError):
        state_of(_upload(S.INITIATED)).require_usable()  # not downloadable before verification


async def _source(sizes: list[int]) -> AsyncIterator[bytes]:
    for i, n in enumerate(sizes):
        yield bytes([i % 256]) * n


async def test_chunk_iterator_emits_fixed_size_parts() -> None:
    it = ChunkIterator(_source([3, 7, 1, 9, 2]), max_bytes=100, part_size=5)
    parts = [p async for p in it]
    assert [len(p.data) for p in parts] == [5, 5, 5, 5, 2] and [p.number for p in parts] == [1, 2, 3, 4, 5]
    assert it.total == 22


async def test_chunk_iterator_enforces_budget_while_reading() -> None:
    it = ChunkIterator(_source([4, 4, 4]), max_bytes=10, part_size=5)
    seen = []
    with pytest.raises(SizeLimitExceededError):
        async for part in it:
            seen.append(part.number)
    assert it.total == 12 and seen == [1]  # stopped at the byte that crossed the limit, not at the end


async def test_chunk_iterator_empty_body_is_one_empty_part() -> None:
    assert [len(p.data) async for p in ChunkIterator(_source([]), max_bytes=10, part_size=5)] == [0]


def test_part_plan() -> None:
    plan = part_plan(200 * MB)
    assert len(plan) == 20 and all(size == 10 * MB for _, size in plan)
    assert part_plan(25 * MB)[-1] == (3, 5 * MB) and part_plan(1) == [(1, 1)]
    with pytest.raises(ValueError):
        part_plan(0)


@pytest.mark.parametrize(
    ("content_type", "head", "ok"),
    [
        ("image/png", b"\x89PNG\r\n\x1a\n....", True),
        ("image/png", b"\xff\xd8\xff\xe0JFIF", False),  # a JPEG declared as PNG
        ("image/jpeg", b"\xff\xd8\xff\xe0JFIF", True),
        ("image/webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", True),
        ("application/pdf", b"%PDF-1.7\n", True),
        ("application/pdf", b"MZ\x90\x00", False),  # a Windows executable
        ("video/mp4", b"\x00\x00\x00\x18ftypmp42", True),
        ("text/csv", b"sku,name,price\nA1,Biryani,19900\n", True),
        ("text/csv", b"sku,name\x00binary", False),
        ("text/csv", "naïve,ok".encode()[:-1] + "é".encode()[:1], True),  # UTF-8 char cut at the window edge
        ("application/x-msdownload", b"MZ", False),  # unknown types fail closed
    ],
)
def test_sniff(content_type: str, head: bytes, ok: bool) -> None:
    assert sniff_matches(content_type, head) is ok


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\menu photo.JPG", "menu photo.JPG"),
        ('evil"; filename=x.exe', "evil__ filename_x.exe"),
        ("..", "file"),
        ("a" * 300 + ".png", "a" * 96 + ".png"),
    ],
)
def test_sanitize_filename(raw: str, clean: str) -> None:
    assert sanitize_filename(raw) == clean


def _principal(surface: Surface) -> Principal:
    return Principal(uuid.uuid4(), surface, uuid.uuid4(), "t", 2**31, 1)


@pytest.mark.parametrize(
    ("surface", "category", "filename", "content_type", "size", "allowed"),
    [
        (Surface.ADMIN, UploadCategory.PRODUCT_IMAGE, "a.jpg", "image/jpeg", 5 * MB, True),
        (Surface.ADMIN, UploadCategory.PRODUCT_IMAGE, "a.jpg", "image/jpeg", 11 * MB, False),  # over 10 MB
        (Surface.ADMIN, UploadCategory.PRODUCT_IMAGE, "a.png", "image/jpeg", 1, False),  # ext/type mismatch
        (Surface.ADMIN, UploadCategory.PRODUCT_IMAGE, "a.exe", "image/jpeg", 1, False),
        (Surface.ADMIN, UploadCategory.BULK_CSV, "menu.csv", "text/csv", 200 * MB, True),
        (Surface.ADMIN, UploadCategory.TICKET_ATTACHMENT, "a.pdf", "application/pdf", 1, False),  # customer-only
        (Surface.CUSTOMER, UploadCategory.TICKET_ATTACHMENT, "a.pdf", "application/pdf", 1, True),
        (Surface.CUSTOMER, UploadCategory.PRODUCT_IMAGE, "a.jpg", "image/jpeg", 1, False),  # admin-only
    ],
)
def test_validation(
    surface: Surface, category: UploadCategory, filename: str, content_type: str, size: int, allowed: bool
) -> None:
    facade = FileUploadFacade(None, None, make_settings())  # type: ignore[arg-type]
    if allowed:
        facade._validate(_principal(surface), category, filename, content_type, size)
    else:
        with pytest.raises(UploadNotAllowedError):
            facade._validate(_principal(surface), category, filename, content_type, size)
