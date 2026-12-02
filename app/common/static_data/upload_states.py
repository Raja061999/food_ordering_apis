"""
PURPOSE:    FileUpload lifecycle states and the allowed transition table (SPEC 1A #14: transition tables live in
            static_data; the State classes in modules/media/states.py enforce them).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.media (states, models, facade, cleanup), migration 0011 (CHECK constraint)

    INITIATED --complete--> UPLOADED --consumer starts--> PROCESSING --checks pass--> READY
        |                                                    |------file is bad-----> REJECTED (+ object deleted)
        |                                                    \\--reaper gives up---> FAILED (our side failed)
        |--complete finds bad size / magic bytes --> REJECTED
        |--abort--> ABORTED
        \\--cleanup job (older than UPLOAD_STALE_AFTER_S)--> EXPIRED
    REJECTED = the FILE is unacceptable (never retried). FAILED = WE could not finish (scanner/storage down for longer
    than UPLOAD_PROCESSING_TIMEOUT_S x attempts); the file itself may be fine.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class FileUploadState(StrEnum):
    """Where an upload is in its lifecycle."""

    INITIATED = "INITIATED"  # multipart created; client is uploading parts
    UPLOADED = "UPLOADED"  # assembled; size + magic bytes verified; `files.uploaded` queued in the outbox
    PROCESSING = "PROCESSING"  # the file processor is checking it (resumable: a redelivered event continues here)
    READY = "READY"  # hashed, re-checked, scanned, derivatives built: fully usable
    REJECTED = "REJECTED"  # the file failed a check; object deleted (reason code in REJECT_REASONS)
    FAILED = "FAILED"  # post-processing could not complete (infrastructure); the reaper gave up
    ABORTED = "ABORTED"  # cancelled by the owner
    EXPIRED = "EXPIRED"  # never completed; aborted by the cleanup job
    PURGED = "PURGED"  # 9c-3: deleted by a retention rule (objects gone; the row stays as the record)


S = FileUploadState
TRANSITIONS: MappingProxyType[FileUploadState, frozenset[FileUploadState]] = MappingProxyType(
    {
        S.INITIATED: frozenset({S.UPLOADED, S.REJECTED, S.ABORTED, S.EXPIRED}),
        S.UPLOADED: frozenset({S.PROCESSING}),
        S.PROCESSING: frozenset({S.READY, S.REJECTED, S.FAILED}),
        S.READY: frozenset({S.PURGED}),  # 9c-3: retention (delivery photos)
        S.REJECTED: frozenset(),
        S.FAILED: frozenset({S.PURGED}),
        S.PURGED: frozenset(),
        S.ABORTED: frozenset(),
        S.EXPIRED: frozenset(),
    }
)
# RULE (3b-2): only READY files are usable (downloads, product images): UPLOADED means "not scanned yet".
USABLE_STATES = frozenset({S.READY})
# Completion already happened (a repeated `complete` call is answered idempotently, not with 409).
COMPLETED_STATES = frozenset({S.UPLOADED, S.PROCESSING, S.READY})


class RejectReason(StrEnum):
    """Why a file was REJECTED / FAILED (stored in file_uploads.reject_code; human text in reject_reason)."""

    SIZE_MISMATCH = "SIZE_MISMATCH"  # assembled size != declared
    SIGNATURE_MISMATCH = "SIGNATURE_MISMATCH"  # first bytes do not match the declared content type
    CHECKSUM_MISMATCH = "CHECKSUM_MISMATCH"  # SHA-256 != client-declared sha256
    MALWARE = "MALWARE"  # virus scanner verdict
    CORRUPT_IMAGE = "CORRUPT_IMAGE"  # Pillow cannot decode it
    IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"  # pixel count over the cap (decompression bomb guard)
    IMAGE_TIMEOUT = "IMAGE_TIMEOUT"  # decoding/resizing exceeded the per-file budget
    OBJECT_MISSING = "OBJECT_MISSING"  # the stored object vanished before processing
    TOO_LARGE = "TOO_LARGE"  # streamed body crossed the category limit
    PROCESSING_TIMEOUT = "PROCESSING_TIMEOUT"  # FAILED: stuck in PROCESSING after every re-queue


# Processing is over: nothing but a retention purge (9c-3) can move these any more. The pipeline skips them, so a
# redelivered `files.uploaded` never re-processes a READY / FAILED upload just because retention may purge it later.
TERMINAL_STATES = frozenset(s for s, nxt in TRANSITIONS.items() if nxt <= {S.PURGED})
# What a retention purge may act on (the objects exist): READY, FAILED.
PURGEABLE_STATES = frozenset(s for s, nxt in TRANSITIONS.items() if S.PURGED in nxt)
