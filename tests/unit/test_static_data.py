"""Static data invariants: transitions, roles (least privilege), GST math, units, upload keys, topics."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode
from app.common.static_data.kafka_topics import Topic, all_topic_names
from app.common.static_data.order_status import (
    CUSTOMER_MODIFIABLE,
    ORDER_TRANSITIONS,
    TERMINAL_STATUSES,
    OrderStatus,
    can_transition,
)
from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.tax_slabs import GstSlabBps, SupplyType, TaxHead, tax_heads, tax_paise
from app.common.static_data.units import Unit, convert, to_base
from app.common.static_data.upload_rules import UploadCategory, extension_of, object_key
from app.messaging.topics import topic_specs


def test_every_error_code_has_a_spec() -> None:
    assert set(ERROR_SPECS) == set(ErrorCode)


def test_order_transitions_are_closed_and_only_pending_is_modifiable() -> None:
    assert set(ORDER_TRANSITIONS) == set(OrderStatus)
    assert {OrderStatus.PENDING} == CUSTOMER_MODIFIABLE
    assert {OrderStatus.REFUNDED} == TERMINAL_STATUSES
    assert can_transition(OrderStatus.PENDING, OrderStatus.CONFIRMED)
    assert not can_transition(OrderStatus.DELIVERED, OrderStatus.PENDING)


def test_roles_least_privilege() -> None:
    assert DEFAULT_ROLES[Role.SUPER_ADMIN].permissions == frozenset(Permission)
    assert Permission.DEBUG_READ not in DEFAULT_ROLES[Role.ADMIN].permissions
    assert DEFAULT_ROLES[Role.RIDER].permissions == {Permission.RIDER_SELF}
    assert Permission.CATALOG_BULK_IMPORT not in DEFAULT_ROLES[Role.OUTLET_MANAGER].permissions
    # Request/approve split: nobody but SUPER_ADMIN/ADMIN holds both halves.
    for role, spec in DEFAULT_ROLES.items():
        if role in (Role.SUPER_ADMIN, Role.ADMIN):
            continue
        assert not {Permission.REFUND_REQUEST, Permission.REFUND_APPROVE} <= spec.permissions, role
        assert not {Permission.WALLET_ADJUST_REQUEST, Permission.WALLET_ADJUST_APPROVE} <= spec.permissions, role


@pytest.mark.parametrize(
    ("supply", "slab", "expected"),
    [
        (SupplyType.INTRA_STATE, GstSlabBps.GST_5, {TaxHead.CGST: 250, TaxHead.SGST: 250}),
        (SupplyType.INTER_STATE, GstSlabBps.GST_18, {TaxHead.IGST: 1800}),
        (SupplyType.INTRA_STATE, GstSlabBps.EXEMPT, {}),
    ],
)
def test_gst_heads(supply: SupplyType, slab: GstSlabBps, expected: dict[TaxHead, int]) -> None:
    assert tax_heads(supply, slab) == expected


def test_tax_rounds_half_up_in_integers() -> None:
    assert tax_paise(10_000, 250) == 250  # Rs 100 @ 2.5% = Rs 2.50
    assert tax_paise(1, 5_000) == 1  # 0.5 paise rounds up
    assert tax_paise(19_999, 250) == 500  # 499.975 -> 500


def test_units() -> None:
    assert to_base(2, Unit.KILOGRAM) == (2000, Unit.GRAM)
    assert convert(1500, Unit.MILLILITRE, Unit.MILLILITRE) == 1500
    assert convert(2, Unit.DOZEN, Unit.PIECE) == 24
    with pytest.raises(ValueError, match="cannot convert"):
        convert(1, Unit.KILOGRAM, Unit.LITRE)
    with pytest.raises(ValueError, match="whole number"):
        convert(1500, Unit.GRAM, Unit.KILOGRAM)


def test_upload_key_never_contains_user_filename() -> None:
    upload_id = uuid.UUID("01927f0e-0000-7000-8000-000000000001")
    key = object_key(UploadCategory.PRODUCT_IMAGE, upload_id, datetime(2026, 10, 1, tzinfo=UTC))
    assert key == f"product_image/2026/10/{upload_id}"
    assert extension_of("../../Biryani.PNG") == "png"
    assert extension_of("noext") == ""


def test_topic_registry_covers_retries_and_dlq() -> None:
    names = {spec.name for spec in topic_specs()}
    assert names == set(all_topic_names())
    assert f"{Topic.ORDERS_EVENTS.value}.retry.5s" in names
    assert f"{Topic.ORDERS_EVENTS.value}.dlq" in names
