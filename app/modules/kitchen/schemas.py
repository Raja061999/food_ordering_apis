"""
PURPOSE:    Request / response models of the kitchen admin API (7a).
LAYER:      modules / kitchen (HTTP schemas)
DEPENDS ON: pydantic, kitchen.models, static_data.kitchen
USED BY:    kitchen.router_admin
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.common.static_data.kitchen import STATION_CODE_PATTERN, KotPriority
from app.modules.kitchen.models import ChefProfile, CommandLog, KitchenStation, Kot, KotItem

StationCode = Annotated[str, StringConstraints(pattern=STATION_CODE_PATTERN)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KotItemOut(BaseModel):
    line_no: int
    name: str = Field(examples=["Chicken Biryani"])
    label: str = Field(examples=["500 g"])
    qty: int


class KotOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    station_code: str = Field(examples=["MAIN"])
    business_date: date
    kot_no: int = Field(examples=[42], description="Per outlet per business day, gap-free")
    status: str = Field(examples=["QUEUED"])
    priority: int = Field(examples=[0], description="0 NORMAL, 1 HIGH, 2 RUSH (higher is cooked first)")
    chef_id: uuid.UUID | None
    assigned_at: datetime | None
    started_at: datetime | None
    done_at: datetime | None
    voided_at: datetime | None
    void_reason: str | None
    print_count: int
    version: int = Field(description="Send back as `expected_version` (optimistic lock)")
    created_at: datetime
    items: list[KotItemOut]

    @classmethod
    def of(cls, kot: Kot, items: list[KotItem]) -> KotOut:
        data: dict[str, Any] = {k: getattr(kot, k) for k in cls.model_fields if k != "items"}
        return cls(**data, items=[KotItemOut.model_validate(i, from_attributes=True) for i in items])


class KotActionIn(_In):
    expected_version: int | None = Field(default=None, description="The ticket version you saw (409 if it changed)")


class KotVoidIn(KotActionIn):
    reason: str = Field(min_length=3, max_length=200, examples=["Customer allergy: remade"])


class KotPriorityIn(_In):
    priority: KotPriority = Field(examples=[2], description="0 NORMAL, 1 HIGH, 2 RUSH")


class AssignIn(_In):
    chef_id: uuid.UUID = Field(description="A chef profile of THIS outlet, active and on shift")


class CommandOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(examples=["ASSIGN_CHEF"])
    target_id: uuid.UUID
    actor_id: uuid.UUID
    params: dict[str, Any] = Field(description="before_chef_id / after_chef_id: what an undo restores")
    undoes_id: uuid.UUID | None
    created_at: datetime

    @classmethod
    def of(cls, row: CommandLog) -> CommandOut:
        return cls.model_validate(row, from_attributes=True)


class ChefIn(_In):
    admin_user_id: uuid.UUID
    skills: list[StationCode] = Field(default_factory=list, max_length=20, examples=[["TANDOOR", "GRILL"]])
    on_shift: bool = False


class ChefPatch(_In):
    version: int
    skills: list[StationCode] | None = Field(default=None, max_length=20)
    on_shift: bool | None = None
    is_active: bool | None = None


class ChefOut(BaseModel):
    id: uuid.UUID
    admin_user_id: uuid.UUID
    name: str
    skills: list[str]
    on_shift: bool
    is_active: bool
    open_kots: int = Field(description="QUEUED + IN_PROGRESS tickets assigned to this chef")
    version: int

    @classmethod
    def of(cls, chef: ChefProfile, name: str, open_kots: int) -> ChefOut:
        return cls(
            id=chef.id,
            admin_user_id=chef.admin_user_id,
            name=name,
            skills=list(chef.skills),
            on_shift=chef.on_shift,
            is_active=chef.is_active,
            open_kots=open_kots,
            version=chef.version,
        )


class StationIn(_In):
    code: StationCode = Field(examples=["TANDOOR"])
    name: str = Field(min_length=2, max_length=60, examples=["Tandoor"])
    capacity: int | None = Field(default=None, ge=1, le=100, description="7b: tickets cooked at once; null = no limit")


class StationPatch(_In):
    version: int
    name: str | None = Field(default=None, min_length=2, max_length=60)
    is_active: bool | None = None
    capacity: int | None = Field(default=None, ge=1, le=100, description="Send null to remove the limit")


class StationOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    is_active: bool
    capacity: int | None
    version: int

    @classmethod
    def of(cls, row: KitchenStation) -> StationOut:
        return cls.model_validate(row, from_attributes=True)


class RoutingIn(_In):
    station_code: StationCode | None = Field(description="null: the category's station (product) / MAIN (category)")


class RoutingOut(BaseModel):
    id: uuid.UUID
    station_code: str | None


class StationLoadOut(BaseModel):
    station_code: str = Field(examples=["TANDOOR"])
    name: str
    capacity: int | None = Field(description="null = no limit (MAIN always)")
    queued: int
    cooking: int = Field(description="IN_PROGRESS tickets")


class AvailabilityIn(_In):
    available: bool = Field(description="false = sold out at this outlet (customers can no longer add / order it)")


class AvailabilityOut(BaseModel):
    variant_id: uuid.UUID
    available: bool
    pending_orders: list[uuid.UUID] = Field(
        description="PENDING orders of this outlet that contain the variant (sold out: staff decide; reject with "
        "ITEM_OUT_OF_STOCK)"
    )
