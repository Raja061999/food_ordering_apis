"""
PURPOSE:    Kitchen persistence (Phase 7a, ADR 0029): kitchen_stations (an outlet's stations), chef_profiles (a staff
            member cooking at an outlet: skills = station codes, on shift), kots + kot_items (kitchen order tickets:
            one per (order, station), numbered per outlet per business day) and command_log (undoable kitchen
            commands: assign / revoke chef).
LAYER:      modules / kitchen (persistence)
DEPENDS ON: common.base.models, static_data.kitchen
USED BY:    modules.kitchen (states, numbering, routing, assignment, commands, service, consumer, router), migration
            0027

RULES (enforced by the DATABASE):
  - one KOT per (order, station): uq_kots_order_station (a redelivered OrderConfirmed cannot create a second one)
  - one number per (outlet, business day): uq_kots_outlet_day_no (numbering takes an advisory lock, then max + 1)
  - a QUEUED / IN_PROGRESS / DONE ticket has no void data, a VOID one has its reason (CHECK void_data)
  - a command is undone at most once: uq_command_log_undoes
PII: none (a KOT shows dish names and quantities, never the customer).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.commands import CommandKind
from app.common.static_data.kitchen import OPEN_KOT_STATUSES, KotPriority, KotStatus

_STATUS = "status IN ('" + "', '".join(KotStatus) + "')"
_OPEN = "status IN ('" + "', '".join(sorted(OPEN_KOT_STATUSES)) + "')"
_KIND = "kind IN ('" + "', '".join(CommandKind) + "')"
_PRIORITY = f"priority BETWEEN {min(KotPriority)} AND {max(KotPriority)}"


class KitchenStation(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A station of one outlet's kitchen (TANDOOR, GRILL, BAR, ...). MAIN needs no row: it is the fallback (and has
    no capacity limit)."""

    __tablename__ = "kitchen_stations"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # 7b: tickets this station cooks at once (IN_PROGRESS); NULL = unlimited. A start beyond it -> 409 (managers may)
    capacity: Mapped[int | None] = mapped_column(SmallInteger, default=None)

    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z][A-Z0-9_]{1,15}$'", name="code_format"),
        CheckConstraint("capacity IS NULL OR capacity > 0", name="capacity_positive"),
        # RULE + PERF: one code per outlet; routing reads an outlet's active codes through it.
        Index("uq_kitchen_stations_outlet_code", "outlet_id", "code", unique=True),
    )


class ChefProfile(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A staff member who cooks at an outlet. `skills` = station codes (empty = any station)."""

    __tablename__ = "chef_profiles"

    admin_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    skills: Mapped[list[str]] = mapped_column(ARRAY(String(16)), nullable=False, default=list, server_default="{}")
    on_shift: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        # RULE + PERF: one profile per (staff member, outlet); "my profile here" is a probe.
        Index("uq_chef_profiles_user_outlet", "admin_user_id", "outlet_id", unique=True),
        # PERF: auto-assign candidates (on-shift chefs of an outlet): partial, tiny.
        Index("ix_chef_profiles_on_shift", "outlet_id", postgresql_where=text("on_shift AND is_active")),
    )


class Kot(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    A kitchen order ticket: the lines of ONE confirmed order that ONE station cooks. Status changes only through
    KotStateMachine (compare-and-set on version); chef changes only through the kitchen commands / claim.
    """

    __tablename__ = "kots"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    station_code: Mapped[str] = mapped_column(String(16), nullable=False)
    business_date: Mapped[date] = mapped_column(Date, nullable=False)  # the outlet's local date at creation
    kot_no: Mapped[int] = mapped_column(Integer, nullable=False)  # 1, 2, 3 ... per (outlet, business_date)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=KotStatus.QUEUED)
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=KotPriority.NORMAL)
    chef_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("chef_profiles.id"), default=None)
    assigned_at: Mapped[datetime | None] = mapped_column(default=None)
    started_at: Mapped[datetime | None] = mapped_column(default=None)
    done_at: Mapped[datetime | None] = mapped_column(default=None)
    voided_at: Mapped[datetime | None] = mapped_column(default=None)
    void_reason: Mapped[str | None] = mapped_column(String(200), default=None)
    print_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint(_PRIORITY, name="priority"),
        CheckConstraint("kot_no > 0", name="kot_no_positive"),
        CheckConstraint("print_count > 0", name="print_count_positive"),
        CheckConstraint("(status = 'VOID') = (voided_at IS NOT NULL AND void_reason IS NOT NULL)", name="void_data"),
        CheckConstraint("status <> 'DONE' OR done_at IS NOT NULL", name="done_data"),
        # RULE: idempotent creation (one ticket per order and station).
        Index("uq_kots_order_station", "order_id", "station_code", unique=True),
        # RULE: gap-free numbering per outlet per business day (the advisory lock serialises max + 1).
        Index("uq_kots_outlet_day_no", "outlet_id", "business_date", "kot_no", unique=True),
        # PERF: the kitchen queue + chef claim (SKIP LOCKED): open tickets of an outlet, priority then age.
        Index(
            "ix_kots_open_queue",
            "outlet_id",
            text("priority DESC"),
            "created_at",
            postgresql_where=text(_OPEN),
        ),
        # PERF: least-load (open tickets per chef) + FK.
        Index("ix_kots_chef_open", "chef_id", postgresql_where=text(f"chef_id IS NOT NULL AND {_OPEN}")),
    )


class KotItem(Base):
    """One line of a KOT (a copy of the order line's name, label and qty: what the cook reads)."""

    __tablename__ = "kot_items"

    kot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kots.id", ondelete="CASCADE"), primary_key=True)
    line_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)  # the order line it comes from
    variant_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    qty: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (CheckConstraint("qty > 0", name="qty_positive"),)


class CommandLog(UUIDPrimaryKeyMixin, Base):
    """
    One executed kitchen command (Command pattern): enough to undo it (`params`: before / after) and who ran it.
    An undo is itself a row (`undoes_id` -> the command it reverted). Append-only by convention (never updated).
    """

    __tablename__ = "command_log"

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)  # "kot"
    target_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    undoes_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("command_log.id"), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_KIND, name="kind"),
        # RULE: a command is undone at most once (two concurrent undos: one wins, the other 409).
        Index("uq_command_log_undoes", "undoes_id", unique=True, postgresql_where=text("undoes_id IS NOT NULL")),
        # PERF: an outlet's command history, newest first.
        Index("ix_command_log_outlet", "outlet_id", text("created_at DESC")),
        # PERF: a ticket's history.
        Index("ix_command_log_target", "target_id"),
    )
