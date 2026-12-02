"""
PURPOSE:    Sensitive-category access: which upload categories a caller may READ beyond their surface permission
            (e.g. kyc_document needs `kyc:read`; `media:manage` never implies it), and the audit row for every
            content read of a sensitive file.
LAYER:      modules / media (application policy)
DEPENDS ON: static_data.upload_rules (SENSITIVE_CATEGORY_PERMISSION), modules.rbac.effective, modules.audit.models
USED BY:    modules.media (facade, proxy, routers)
"""

from __future__ import annotations

from dataclasses import dataclass

from app.common.static_data.upload_rules import SENSITIVE_CATEGORY_PERMISSION
from app.core.context import get_request_context
from app.core.uow import UnitOfWork
from app.modules.audit.models import AuditLog
from app.modules.auth.principal import Principal
from app.modules.media.models import FileUpload
from app.modules.rbac.dependencies import PermissionDeniedError
from app.modules.rbac.effective import EffectivePermissions


@dataclass(frozen=True, slots=True)
class ReadPolicy:
    """Sensitive categories the caller may NOT read (empty = everything their surface allows)."""

    hidden: frozenset[str] = frozenset()

    @classmethod
    def for_admin(cls, permissions: EffectivePermissions) -> ReadPolicy:
        return cls(
            frozenset(c.value for c, perm in SENSITIVE_CATEGORY_PERMISSION.items() if not permissions.allows(perm))
        )

    def require(self, upload: FileUpload) -> None:
        """403 naming the missing permission (the caller already passed the surface permission)."""
        if upload.category in self.hidden:
            raise PermissionDeniedError(
                f"Missing required permission: {SENSITIVE_CATEGORY_PERMISSION[upload.category]}"  # type: ignore[index]
            )


def is_sensitive(upload: FileUpload) -> bool:
    return upload.category in SENSITIVE_CATEGORY_PERMISSION


def audit_sensitive_read(
    uow: UnitOfWork, principal: Principal, upload: FileUpload, *, via: str, byte_range: str | None = None
) -> None:
    """Record a content read of a sensitive file (committed by the caller together with nothing else)."""
    ctx = get_request_context()
    uow.session.add(
        AuditLog(
            actor_id=principal.subject_id,
            actor_audience=principal.audience.value,
            action="upload.download",
            entity_type="file_upload",
            entity_id=str(upload.id),
            before=None,
            after={"category": upload.category, "via": via, "range": byte_range, "owner_id": str(upload.owner_id)},
            request_id=ctx.request_id if ctx else None,
            trace_id=ctx.trace_id if ctx else None,
            ip=(ctx.scope or {}).get("client", (None,))[0] if ctx and ctx.scope else None,
        )
    )
