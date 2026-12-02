"""The from-scratch geohash (app/algorithms/geohash.py): reference vectors, decode round trip, neighbours, and the
pre-filter guarantee (every point within the radius lies in one of the 9 cells)."""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.algorithms.geohash import cells_within, decode, encode, neighbours, precision_for


def test_reference_vectors() -> None:
    assert encode(57.64911, 10.40744, 11) == "u4pruydqqvj"  # the classic example
    assert encode(42.605, -5.603, 5) == "ezs42"
    assert encode(12.9716, 77.5946, 6) == "tdr1v9"  # Bengaluru


def test_decode_contains_the_point_and_prefixes_nest() -> None:
    box = decode(encode(12.9716, 77.5946, 7))
    assert box.lat_min <= 12.9716 <= box.lat_max and box.lng_min <= 77.5946 <= box.lng_max
    assert encode(12.9716, 77.5946, 7).startswith(encode(12.9716, 77.5946, 5))


def test_neighbours_are_adjacent_and_distinct() -> None:
    cell = encode(12.9716, 77.5946, 6)
    around = neighbours(cell)
    assert len(set(around)) == 8 and cell not in around
    box = decode(cell)
    for n in around:
        b = decode(n)  # shares an edge or a corner: the boxes touch
        assert b.lat_min <= box.lat_max + 1e-9 and b.lat_max >= box.lat_min - 1e-9
        assert b.lng_min <= box.lng_max + 1e-9 and b.lng_max >= box.lng_min - 1e-9


def test_longitude_wraps_at_the_antimeridian() -> None:
    around = neighbours(encode(0.0, 179.999, 4))
    assert any(decode(n).lng_max <= -170 for n in around)


def test_bad_input_is_refused() -> None:
    with pytest.raises(ValueError, match="lat"):
        encode(91, 0)
    with pytest.raises(ValueError, match="geohash"):
        decode("a1")


def test_precision_grows_as_the_radius_shrinks() -> None:
    assert precision_for(5_000, 12.97) < precision_for(500, 12.97)


def _offset(lat: float, lng: float, metres: float, bearing: float) -> tuple[float, float]:
    dlat = metres * math.cos(bearing) / 111_320.0
    dlng = metres * math.sin(bearing) / (111_320.0 * math.cos(math.radians(lat)))
    return lat + dlat, lng + dlng


@settings(max_examples=400, deadline=None)
@given(
    lat=st.floats(-60, 60),
    lng=st.floats(-179, 179),
    radius=st.floats(100, 20_000),
    frac=st.floats(0, 0.999),
    bearing=st.floats(0, 2 * math.pi),
)
def test_every_point_within_the_radius_is_in_the_nine_cells(
    lat: float, lng: float, radius: float, frac: float, bearing: float
) -> None:
    p, cells = cells_within(lat, lng, radius)
    plat, plng = _offset(lat, lng, radius * frac, bearing)
    assert encode(plat, plng, p) in cells
