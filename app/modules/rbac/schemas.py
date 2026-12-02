"""
PURPOSE:    Request/response schemas for RBAC and staff-account endpoints.
LAYER:      modules / rbac (API contract)
DEPENDS ON: pydantic
USED BY:    modules.rbac.router, modules.admin_users.router

SAFETY: request models forbid unknown fields; responses never include password hashes, token versions or secrets.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator

PermissionCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z_]+:[a-z_]+$", max_length=64),
    Field(description="`module:action`", examples=["order:read"]),
]
RoleName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z][A-Z0-9_]{1,63}$"),
    Field(description="UPPER_SNAKE_CASE, unique", examples=["SHIFT_SUPERVISOR"]),
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- permissions / roles
class PermissionOut(BaseModel):
    """One catalogue entry."""

    model_config = ConfigDict(from_attributes=True)

    code: str = Field(examples=["order:assign_rider"])
    module: str = Field(examples=["order"])
    description: str = Field(examples=["Assign rider (order)"])


class RoleSummaryOut(BaseModel):
    """Role in a list."""

    id: uuid.UUID
    name: str = Field(examples=["CASHIER"])
    description: str
    is_system: bool
    version: int = Field(description="Send back as `version` on PATCH (optimistic locking)", examples=[1])
    permission_count: int
    holder_count: int = Field(description="Assignments using this role")


class RoleOut(BaseModel):
    """Role with its permissions."""

    id: uuid.UUID
    name: str
    description: str
    is_system: bool
    version: int
    permissions: list[str] = Field(examples=[["order:read", "kot:read"]])


class RoleCreateRequest(_Request):
    """New custom role."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "SHIFT_SUPERVISOR",
                    "description": "Front-of-house lead",
                    "permissions": ["order:read", "pos:operate"],
                }
            ]
        },
    )

    name: RoleName
    description: str = Field(default="", max_length=500)
    permissions: list[PermissionCode] = Field(default_factory=list, max_length=200)


class RoleUpdateRequest(_Request):
    """Rename / re-describe (system roles: description only)."""

    name: RoleName | None = None
    description: str | None = Field(default=None, max_length=500)
    version: int = Field(ge=1, description="The `version` you last read (409 STALE_VERSION if it changed)")


class RolePermissionsRequest(_Request):
    """Permissions to add to a role."""

    permissions: list[PermissionCode] = Field(min_length=1, max_length=200)


# ---------------------------------------------------------------- assignments / overrides
class AssignRoleRequest(_Request):
    """Assign a role, globally (no outlet) or for one outlet."""

    role_id: uuid.UUID
    outlet_id: uuid.UUID | None = Field(default=None, description="Omit for a GLOBAL assignment")


class AssignmentOut(BaseModel):
    """One role assignment."""

    id: uuid.UUID
    role_id: uuid.UUID
    role_name: str = Field(examples=["OUTLET_MANAGER"])
    outlet_id: uuid.UUID | None = Field(description="null = global")
    created_at: datetime


class OverrideRequest(_Request):
    """Create or replace the override for (user, permission, scope)."""

    permission: PermissionCode
    effect: Literal["ALLOW", "DENY"] = Field(description="DENY always wins over role grants")
    outlet_id: uuid.UUID | None = Field(default=None, description="Omit for a GLOBAL override")
    reason: str | None = Field(default=None, max_length=500, examples=["Covering for the night manager"])


class OverrideOut(BaseModel):
    """One override."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    permission_code: str
    effect: str
    outlet_id: uuid.UUID | None
    reason: str | None
    created_at: datetime


class MyPermissionsOut(BaseModel):
    """What the caller may do."""

    admin_id: uuid.UUID
    is_super_admin: bool = Field(description="True = every permission everywhere (bypass)")
    permissions: dict[str, list[str]] = Field(
        description='permission -> scopes ("*" = global, else outlet ids)', examples=[{"order:read": ["*"]}]
    )
    denied: dict[str, list[str]] = Field(description="DENY overrides (they win over grants)")


# ---------------------------------------------------------------- staff accounts
class AdminUserCreateRequest(_Request):
    """New staff account. No password field by design: the user sets it via the emailed invite link."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"email": "asha@example.com", "name": "Asha Rao", "role_id": None}]},
    )

    email: EmailStr
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    phone: Annotated[str, StringConstraints(pattern=r"^\+[1-9]\d{7,14}$")] | None = None
    role_id: uuid.UUID | None = Field(default=None, description="Optional initial role (no-escalation applies)")
    outlet_id: uuid.UUID | None = Field(default=None, description="Scope of the initial role; omit for global")

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class AdminUserOut(BaseModel):
    """A staff account (no hashes, no token versions)."""

    id: uuid.UUID
    email: str
    name: str
    phone: str | None
    is_active: bool
    status: str = Field(description="INVITED | ACTIVE | DISABLED", examples=["INVITED"])
    roles: list[str] = Field(description='Role names; outlet-scoped ones as "ROLE@<outlet_id>"')
    last_login_at: datetime | None
    created_at: datetime


class InviteOut(BaseModel):
    """Where the invite went (never the token)."""

    invite_sent_to: str = Field(examples=["a***@example.com"])
    invite_expires_in_s: int = Field(examples=[172800])


class AdminUserCreatedOut(InviteOut):
    """Created (INVITED) account + where the invite went."""

    user: AdminUserOut


class AdminUserPageOut(BaseModel):
    """A keyset page."""

    items: list[AdminUserOut]
    next_before_id: uuid.UUID | None = Field(description="Pass as `before_id` for the next page; null = last page")
