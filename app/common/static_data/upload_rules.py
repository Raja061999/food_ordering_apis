"""
PURPOSE:    Per-category upload rules: max size, allowed extensions and content types (SPEC 2.9).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.media (FileUploadFacade validation, magic-byte check), scripts/s3_setup.py

SAFETY: extension AND declared content type must both match; magic bytes are re-checked after upload.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

MB = 1024 * 1024
PART_SIZE_BYTES = 10 * MB
PRESIGNED_URL_TTL_S = 15 * 60


class UploadCategory(StrEnum):
    """What the file is for; also the first S3 key segment."""

    PRODUCT_IMAGE = "product_image"
    KYC_DOCUMENT = "kyc_document"
    TICKET_ATTACHMENT = "ticket_attachment"
    BULK_CSV = "bulk_csv"
    VIDEO = "video"
    INVOICE_PDF = "invoice_pdf"
    DELIVERY_PHOTO = "delivery_photo"  # 9c-3: a rider's handover / doorstep photo (sensitive; derivative-only)


@dataclass(frozen=True, slots=True)
class UploadRule:
    """Validation rule for one category."""

    max_bytes: int
    extensions: frozenset[str]
    content_types: frozenset[str]


_IMAGE = UploadRule(
    10 * MB, frozenset({"jpg", "jpeg", "png", "webp"}), frozenset({"image/jpeg", "image/png", "image/webp"})
)
_DOC = UploadRule(
    25 * MB,
    frozenset({"pdf", "jpg", "jpeg", "png"}),
    frozenset({"application/pdf", "image/jpeg", "image/png"}),
)

UPLOAD_RULES: MappingProxyType[UploadCategory, UploadRule] = MappingProxyType(
    {
        UploadCategory.PRODUCT_IMAGE: _IMAGE,
        UploadCategory.DELIVERY_PHOTO: _IMAGE,
        UploadCategory.KYC_DOCUMENT: _DOC,
        UploadCategory.TICKET_ATTACHMENT: _DOC,
        UploadCategory.INVOICE_PDF: UploadRule(25 * MB, frozenset({"pdf"}), frozenset({"application/pdf"})),
        UploadCategory.BULK_CSV: UploadRule(
            200 * MB, frozenset({"csv"}), frozenset({"text/csv", "application/vnd.ms-excel"})
        ),
        UploadCategory.VIDEO: UploadRule(200 * MB, frozenset({"mp4", "webm"}), frozenset({"video/mp4", "video/webm"})),
    }
)


def object_key(category: UploadCategory, upload_id: uuid.UUID, at: datetime) -> str:
    """
    S3 object key `{category}/{yyyy}/{mm}/{uuid}`.

    SAFETY: the user's filename NEVER appears in the key (path traversal, PII, enumeration); it is stored
    sanitized in the DB for display only.
    """
    return f"{category.value}/{at:%Y}/{at:%m}/{upload_id}"


def extension_of(filename: str) -> str:
    """Lower-cased extension without the dot ('' if none). Used with the category allowlist."""
    _, dot, ext = filename.rpartition(".")
    return ext.lower() if dot else ""


# Extension -> the content types it may declare (both must match the category rule AND each other).
EXTENSION_TYPES: MappingProxyType[str, frozenset[str]] = MappingProxyType(
    {
        "jpg": frozenset({"image/jpeg"}),
        "jpeg": frozenset({"image/jpeg"}),
        "png": frozenset({"image/png"}),
        "webp": frozenset({"image/webp"}),
        "pdf": frozenset({"application/pdf"}),
        "csv": frozenset({"text/csv", "application/vnd.ms-excel"}),
        "mp4": frozenset({"video/mp4"}),
        "webm": frozenset({"video/webm"}),
    }
)

MAGIC_SNIFF_BYTES = 4096  # ranged GET size for the content check


def _looks_like_text(head: bytes) -> bool:
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:  # a multibyte character cut at the window edge is fine
        return exc.start >= len(head) - 3
    return True


_SIGNATURES: MappingProxyType[str, Callable[[bytes], bool]] = MappingProxyType(
    {
        "image/jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
        "image/png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
        "application/pdf": lambda h: h.startswith(b"%PDF-"),
        "video/mp4": lambda h: h[4:8] == b"ftyp",
        "video/webm": lambda h: h.startswith(b"\x1a\x45\xdf\xa3"),
        "text/csv": _looks_like_text,
        "application/vnd.ms-excel": _looks_like_text,  # what browsers send for .csv on Windows
    }
)


def sniff_matches(content_type: str, head: bytes) -> bool:
    """
    SAFETY: does the file START like the declared type? (A renamed .exe declared as image/png fails here.)
    CSV has no signature: it must decode as UTF-8 text without NUL bytes in the sniffed window.
    Unknown types never match (fail closed).
    """
    check = _SIGNATURES.get(content_type)
    return bool(check and check(head))


def part_plan(size: int, part_size: int = PART_SIZE_BYTES) -> list[tuple[int, int]]:
    """
    (part_number, part_size) for a file of `size` bytes: every part `part_size` except a shorter last one.
    S3 rules respected: parts 1..10000, every part but the last >= 5 MiB.
    """
    if size <= 0:
        raise ValueError("size must be positive")
    full, rest = divmod(size, part_size)
    plan = [(n, part_size) for n in range(1, full + 1)]
    if rest:
        plan.append((full + 1, rest))
    if len(plan) > 10_000:
        raise ValueError("too many parts")
    return plan


# Which categories each API surface may upload (keys = Surface values). Rider KYC arrives with the rider module.
SURFACE_CATEGORIES: MappingProxyType[str, frozenset[UploadCategory]] = MappingProxyType(
    {
        "admin": frozenset(
            {
                UploadCategory.PRODUCT_IMAGE,
                UploadCategory.BULK_CSV,
                UploadCategory.VIDEO,
                UploadCategory.INVOICE_PDF,
                UploadCategory.KYC_DOCUMENT,
            }
        ),
        "customer": frozenset({UploadCategory.TICKET_ATTACHMENT}),
    }
)
MAX_UPLOAD_BYTES = max(rule.max_bytes for rule in UPLOAD_RULES.values())

# Sensitive categories: reading them (metadata, download URL, content) needs this permission IN ADDITION to the
# surface's normal one (admin: media:manage), and every content read is audited. Uploading needs only the normal one.
SENSITIVE_CATEGORY_PERMISSION: MappingProxyType[UploadCategory, str] = MappingProxyType(
    {UploadCategory.KYC_DOCUMENT: "kyc:read", UploadCategory.DELIVERY_PHOTO: "delivery:photo_read"}
)
SENSITIVE_CATEGORIES = frozenset(SENSITIVE_CATEGORY_PERMISSION)

# 9c-3: categories whose ORIGINAL is never served. The original keeps the camera's EXIF (GPS: the customer's door,
# the rider's position); only the re-encoded derivative `main` (metadata stripped, imaging.py) may be downloaded, by
# every route (media's generic download-url / content proxy included). No derivative yet -> nothing to serve.
DERIVATIVE_ONLY_CATEGORIES: frozenset[UploadCategory] = frozenset({UploadCategory.DELIVERY_PHOTO})
SERVED_DERIVATIVE = "main"

# 9c-3: categories uploaded ONLY through their own feature's routes (never media's generic init): a delivery photo
# is started on the delivery it belongs to, by the rider who carries it.
FEATURE_ONLY_CATEGORIES: frozenset[UploadCategory] = frozenset({UploadCategory.DELIVERY_PHOTO})


# ---------------------------------------------------------------- public product images
# RULE: the public bucket holds ONLY copies of product images, one prefix per (product, upload):
#   products/{product_id}/{upload_id}/main.webp, thumb_800.webp, thumb_200.webp   (sanitized derivatives)
# Replacing or removing a product image deletes the whole prefix, so no copy (main or thumbnail) is left behind.
PUBLIC_IMAGE_FILES = ("main", "thumb_800", "thumb_200")
THUMBNAIL_SIZES = (200, 800)


def public_image_prefix(product_id: uuid.UUID, upload_id: uuid.UUID) -> str:
    """Prefix holding every public copy of one attached image."""
    return f"products/{product_id}/{upload_id}/"


def public_prefix_of(key: str) -> str | None:
    """The per-image prefix of a public key, or None for a legacy flat key (`products/{p}/{u}.{ext}`, 3b-1)."""
    parts = key.split("/")
    return "/".join(parts[:3]) + "/" if len(parts) >= 4 and parts[0] == "products" else None


def public_image_urls(base_url: str, image_key: str | None) -> tuple[str | None, dict[str, str] | None]:
    """(image_url, {"200": url, "800": url}) for a product's image_key; legacy flat keys have no thumbnails."""
    if not image_key:
        return None, None
    prefix = public_prefix_of(image_key)
    thumbs = {str(size): f"{base_url}/{prefix}thumb_{size}.webp" for size in THUMBNAIL_SIZES} if prefix else None
    return f"{base_url}/{image_key}", thumbs
