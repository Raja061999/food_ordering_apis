"""
PURPOSE:    The FileUpload lifecycle as State objects: each state knows which actions it allows and which states it
            may move to (transition table: common/static_data/upload_states.py).
LAYER:      modules / media (domain, pure)
DEPENDS ON: common.static_data.upload_states, core.exceptions
USED BY:    modules.media.facade, modules.media.proxy, modules.media.cleanup, modules.catalog (image attach)
"""

from __future__ import annotations

from typing import ClassVar

from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.upload_states import TRANSITIONS, USABLE_STATES, FileUploadState
from app.core.exceptions import ConflictError
from app.modules.media.models import FileUpload

S = FileUploadState


class UploadStateConflictError(ConflictError):
    """409 UPLOAD_STATE_CONFLICT: the action is not allowed in the upload's current state."""

    code = ErrorCode.UPLOAD_STATE_CONFLICT


class UploadNotReadyError(UploadStateConflictError):
    """409 UPLOAD_NOT_READY: the file exists but has not passed post-processing (or failed it)."""

    code = ErrorCode.UPLOAD_NOT_READY


class UploadState:
    """
    PATTERN: State. One object per lifecycle state; callers ask the state what is allowed instead of scattering
        `if upload.state == ...` checks across the facade, the proxy, the cleanup job and the catalog.

    WHY: an upload can be completed only while INITIATED, downloaded only once verified, attached to a product only
        when usable, and nothing may leave a terminal state. Encoding that once (with the transition table in
        static_data) makes illegal moves impossible to forget, and 3b-2 adds post-processing by adding transitions,
        not by editing every caller.

    HOW TO EXTEND: add the state to FileUploadState + TRANSITIONS, subclass UploadState, register it in _STATES.

    USED BY: FileUploadFacade (complete/abort/resume), ProtectedStorageProxy (download), cleanup, CatalogService.
    """

    name: ClassVar[FileUploadState]
    accepts_parts: ClassVar[bool] = False  # resume / complete / abort / streamed parts
    usable: ClassVar[bool] = False  # downloadable, attachable

    def can_move_to(self, target: FileUploadState) -> bool:
        return target in TRANSITIONS[self.name]

    def move(self, upload: FileUpload, target: FileUploadState) -> None:
        """Apply a transition or raise 409 (the row should be locked FOR UPDATE by the caller)."""
        if not self.can_move_to(target):
            raise UploadStateConflictError(f"Upload is {self.name}; cannot become {target}.")
        upload.state = target

    def require_parts(self) -> None:
        if not self.accepts_parts:
            raise UploadStateConflictError(f"Upload is {self.name}; it no longer accepts parts.")

    def require_usable(self) -> None:
        if not self.usable:
            raise UploadNotReadyError(f"Upload is {self.name}; it is usable once READY (after scanning).")


class InitiatedState(UploadState):
    name = S.INITIATED
    accepts_parts = True


class UploadedState(UploadState):
    """Assembled and signature-checked; waiting for the file processor (not usable yet: not scanned)."""

    name = S.UPLOADED


class ProcessingState(UploadState):
    """The file processor owns it. A redelivered / re-queued event resumes from here (idempotent pipeline)."""

    name = S.PROCESSING


class ReadyState(UploadState):
    name = S.READY
    usable = True


class RejectedState(UploadState):
    name = S.REJECTED


class AbortedState(UploadState):
    name = S.ABORTED


class ExpiredState(UploadState):
    name = S.EXPIRED


class FailedState(UploadState):
    """Post-processing could not finish (infrastructure); the reaper gave up after its re-queues."""

    name = S.FAILED


class PurgedState(UploadState):
    """9c-3: deleted by a retention rule (delivery photos): the objects are gone, the row stays as the record."""

    name = S.PURGED


_STATES: dict[FileUploadState, UploadState] = {
    cls.name: cls()
    for cls in (
        InitiatedState,
        UploadedState,
        ProcessingState,
        ReadyState,
        RejectedState,
        AbortedState,
        ExpiredState,
        FailedState,
        PurgedState,
    )
}
assert set(_STATES) == set(FileUploadState)  # noqa: S101 - import-time invariant: every state has its class
assert {s for s, st in _STATES.items() if st.usable} == set(USABLE_STATES)  # noqa: S101 - import-time invariant


def state_of(upload: FileUpload) -> UploadState:
    """The State object for an upload row."""
    return _STATES[FileUploadState(upload.state)]
