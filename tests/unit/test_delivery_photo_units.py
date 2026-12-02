"""
Unit tests for photo proof of delivery (Phase 9c-3, ADR 0047): what is served (the clean derivative only), the window,
where the category may be uploaded and who may read it, the PURGED state, and the permission's explicit-only rule.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.delivery import DeliveryStatus
from app.common.static_data.permissions_catalogue import EXPLICIT_ONLY, Permission, read_only
from app.common.static_data.upload_rules import (
    DERIVATIVE_ONLY_CATEGORIES,
    FEATURE_ONLY_CATEGORIES,
    SENSITIVE_CATEGORY_PERMISSION,
    SURFACE_CATEGORIES,
    UPLOAD_RULES,
    UploadCategory,
)
from app.common.static_data.upload_states import PURGEABLE_STATES, TERMINAL_STATES, FileUploadState
from app.modules.delivery.models import Delivery
from app.modules.delivery.photos import in_window
from app.modules.media.facade import FileUploadFacade, UploadNotAllowedError
from app.modules.media.models import FileUpload
from app.modules.media.pipeline import ProductImagePipeline
from app.modules.media.proxy import served_object
from app.modules.media.states import UploadNotReadyError
from tests.conftest import make_settings

PHOTO = UploadCategory.DELIVERY_PHOTO
S = FileUploadState


def _upload(category: UploadCategory, derivatives: dict[str, str] | None = None) -> FileUpload:
    return FileUpload(
        id=uuid.uuid4(),
        category=category,
        object_key=f"{category}/2026/12/x",
        filename="door.jpg",
        content_type="image/jpeg",
        derivatives=derivatives or {},
    )


def test_a_delivery_photo_is_only_ever_served_as_its_clean_derivative() -> None:
    product = served_object(_upload(UploadCategory.PRODUCT_IMAGE))
    assert (product.key, product.content_type) == ("product_image/2026/12/x", "image/jpeg")  # unchanged
    photo = served_object(_upload(PHOTO, {"main": "derivatives/u/main.webp", "thumb_200": "t"}))
    assert (photo.key, photo.filename, photo.content_type) == ("derivatives/u/main.webp", "door.webp", "image/webp")
    with pytest.raises(UploadNotReadyError):  # no clean copy: nothing is served (never the original as a fallback)
        served_object(_upload(PHOTO))


def _delivery(status: DeliveryStatus, finished_ago_min: float | None = None) -> Delivery:
    now = datetime.now(UTC)
    finished = None if finished_ago_min is None else now - timedelta(minutes=finished_ago_min)
    return Delivery(status=status, finished_at=finished)


@pytest.mark.parametrize(
    ("status", "ago", "allowed"),
    [
        (DeliveryStatus.ACCEPTED, None, False),
        (DeliveryStatus.PICKED_UP, None, True),
        (DeliveryStatus.DELIVERED, 5, True),
        (DeliveryStatus.FAILED, 29, True),
        (DeliveryStatus.DELIVERED, 31, False),
        (DeliveryStatus.CANCELLED, 1, False),
    ],
)
def test_the_window_runs_from_pickup_to_shortly_after_the_end(
    status: DeliveryStatus, ago: float | None, allowed: bool
) -> None:
    settings = make_settings()
    assert settings.DELIVERY_PHOTO_WINDOW_MINUTES == 30
    assert in_window(_delivery(status, ago), datetime.now(UTC), settings) is allowed


def test_the_category_is_feature_only_sensitive_and_re_encoded() -> None:
    assert all(PHOTO not in cats for cats in SURFACE_CATEGORIES.values())  # no generic upload route takes it
    assert PHOTO in FEATURE_ONLY_CATEGORIES and PHOTO in DERIVATIVE_ONLY_CATEGORIES
    assert SENSITIVE_CATEGORY_PERMISSION[PHOTO] == Permission.DELIVERY_PHOTO_READ.value
    assert PHOTO.value in ProductImagePipeline.categories  # scanned AND re-encoded (EXIF / GPS dropped)
    assert UPLOAD_RULES[PHOTO].max_bytes == 10 * 1024 * 1024
    assert UPLOAD_RULES[PHOTO].content_types == {"image/jpeg", "image/png", "image/webp"}


def test_the_generic_init_refuses_the_category_and_the_feature_route_allows_it() -> None:
    facade = FileUploadFacade.__new__(FileUploadFacade)
    principal: Any = type("P", (), {"audience": type("A", (), {"value": "admin"})()})()
    with pytest.raises(UploadNotAllowedError):
        facade._validate(principal, PHOTO, "door.jpg", "image/jpeg", 1000)
    facade._validate(principal, PHOTO, "door.jpg", "image/jpeg", 1000, frozenset({PHOTO}))  # no error
    with pytest.raises(UploadNotAllowedError):  # the feature route still enforces the rule (no PDF door photo)
        facade._validate(principal, PHOTO, "door.pdf", "application/pdf", 1000, frozenset({PHOTO}))


def test_purged_is_reachable_only_from_ready_or_failed_and_ready_stays_terminal_for_the_pipeline() -> None:
    assert frozenset({S.READY, S.FAILED}) == PURGEABLE_STATES
    assert {S.READY, S.FAILED, S.REJECTED, S.ABORTED, S.EXPIRED, S.PURGED} == TERMINAL_STATES  # never re-processed


def test_the_photo_permission_is_explicit_only_and_granted_by_name() -> None:
    p = Permission.DELIVERY_PHOTO_READ
    assert p in EXPLICIT_ONLY
    assert p not in read_only(frozenset(Permission))  # an "everything readable" role never sweeps it in
    holders = {r for r, spec in DEFAULT_ROLES.items() if p in spec.permissions}
    assert holders == {Role.SUPER_ADMIN, Role.OUTLET_MANAGER, Role.DELIVERY_MANAGER, Role.SUPPORT_AGENT}
