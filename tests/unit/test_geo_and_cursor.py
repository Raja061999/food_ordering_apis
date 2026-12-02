"""GeoJSON polygon validation, keyset cursor round-trip and tamper handling, outlet scope helper."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.common.static_data.catalog import ProductSort
from app.core.exceptions import InvalidInputError
from app.modules.catalog.read_repository import ProductQuery, decode_cursor, encode_cursor
from app.modules.outlets.geo import GeoJsonPolygon
from app.modules.rbac.effective import EffectivePermissions

SQUARE = [[77.60, 12.95], [77.66, 12.95], [77.66, 13.00], [77.60, 13.00], [77.60, 12.95]]


def test_polygon_valid_and_wkt() -> None:
    poly = GeoJsonPolygon(type="Polygon", coordinates=[SQUARE])
    assert poly.to_wkt().startswith("POLYGON((77.6 12.95, 77.66 12.95")


@pytest.mark.parametrize(
    "rings",
    [
        [SQUARE[:-1]],  # not closed
        [SQUARE[:3]],  # too few points
        [[[200, 0], [1, 1], [2, 2], [200, 0]]],  # lng out of range
        [SQUARE, SQUARE],  # holes not supported
    ],
)
def test_polygon_rejected(rings: list[list[list[float]]]) -> None:
    with pytest.raises(ValidationError):
        GeoJsonPolygon(type="Polygon", coordinates=rings)


@pytest.mark.parametrize(
    ("sort", "key"),
    [
        (ProductSort.NAME, "Biryani"),
        (ProductSort.PRICE_ASC, 19900),
        (ProductSort.RELEVANCE, 0.4285714328289032),
        (ProductSort.NEWEST, datetime(2026, 10, 2, 10, 0, tzinfo=UTC).isoformat()),
    ],
)
def test_cursor_round_trip(sort: ProductSort, key: object) -> None:
    pid = uuid.uuid4()
    k0, k1 = decode_cursor(encode_cursor(sort, [key, str(pid)]), sort)
    assert k1 == pid
    assert (k0.isoformat() if isinstance(k0, datetime) else k0) == key


def test_cursor_tampering_is_400() -> None:
    cursor = encode_cursor(ProductSort.NAME, ["a", str(uuid.uuid4())])
    for bad in ("garbage!!", cursor[:-3], encode_cursor(ProductSort.NAME, ["a"])):
        with pytest.raises(InvalidInputError):
            decode_cursor(bad, ProductSort.NAME)
    with pytest.raises(InvalidInputError):  # cursor of another sort
        decode_cursor(cursor, ProductSort.PRICE_ASC)


def test_relevance_without_query_falls_back_to_name() -> None:
    assert ProductQuery(sort=ProductSort.RELEVANCE).effective_sort == ProductSort.NAME
    assert ProductQuery(q="bir", sort=ProductSort.RELEVANCE).effective_sort == ProductSort.RELEVANCE


def test_outlet_scope() -> None:
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    scoped = EffectivePermissions(admin_id="x", grants={"outlet:read": frozenset({a})})
    assert scoped.allows_somewhere("outlet:read") and not scoped.allows("outlet:read")
    assert scoped.outlet_scope("outlet:read").contains(a) and not scoped.outlet_scope("outlet:read").contains(b)
    glob = EffectivePermissions(
        admin_id="x", grants={"outlet:read": frozenset({"*"})}, denies={"outlet:read": frozenset({b})}
    )
    scope = glob.outlet_scope("outlet:read")
    assert scope.only is None and scope.contains(a) and not scope.contains(b)
    assert not EffectivePermissions(admin_id="x").allows_somewhere("outlet:read")
