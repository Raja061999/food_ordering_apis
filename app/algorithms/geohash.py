"""
PURPOSE:    From-scratch geohash (SPEC 2.16): encode a (lat, lng) to a base-32 cell id whose prefixes are ever larger
            enclosing cells, decode a cell to its bounding box, and find a cell's 8 neighbours. Used as the rider
            candidate PRE-FILTER (9a, ADR 0040): "riders within R of the outlet" first narrows to the outlet's cell
            and its neighbours at a precision whose cell is at least R wide, then PostGIS ST_DWithin decides exactly.
LAYER:      algorithms (pure, no I/O)
DEPENDS ON: stdlib only
USED BY:    modules.delivery.positions (the stored cell), modules.delivery.strategies (the candidate cells)

How it works: longitude and latitude are bisected alternately (longitude first); each bisection appends one bit
(1 = upper half). Every 5 bits become one base-32 character. A longer hash = a smaller cell inside the shorter one.
Neighbours: decode the cell's centre, step one cell width / height in each direction, re-encode at the same
precision (correct across character boundaries without the classic lookup tables; longitude wraps, latitude clamps).

Complexity (p = precision in characters):
  encode / decode   : O(p) time (5 bisections per character), O(p) space
  neighbours        : O(p) (8 encodes)
  cells_within(m)   : O(p) to pick the precision + O(p) for the 9 cells

Cell size at the equator (lat x lng): p=4 ~ 19.5 x 39.1 km, p=5 ~ 4.9 x 4.9 km, p=6 ~ 1.2 x 0.61 km.
Pitfall: a point can be near a cell EDGE, so "the same cell" is never enough: always use the cell + its 8 neighbours
with cells at least as wide as the search radius. Near the poles cells shrink in longitude (we clamp; delivery
areas are nowhere near them).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"  # geohash's alphabet: no a, i, l, o
_INDEX = {c: i for i, c in enumerate(BASE32)}
_EARTH_M_PER_DEG_LAT = 111_320.0


@dataclass(frozen=True, slots=True)
class Box:
    """A cell's bounding box (degrees)."""

    lat_min: float
    lat_max: float
    lng_min: float
    lng_max: float

    @property
    def centre(self) -> tuple[float, float]:
        return (self.lat_min + self.lat_max) / 2, (self.lng_min + self.lng_max) / 2


def encode(lat: float, lng: float, precision: int = 6) -> str:
    """The cell of (lat, lng) with `precision` characters."""
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("lat must be within -90..90 and lng within -180..180")
    if not 1 <= precision <= 12:
        raise ValueError("precision must be 1..12")
    lat_lo, lat_hi, lng_lo, lng_hi = -90.0, 90.0, -180.0, 180.0
    out: list[str] = []
    bits, bit_count, even = 0, 0, True  # even bit = longitude
    while len(out) < precision:
        if even:
            mid = (lng_lo + lng_hi) / 2
            if lng >= mid:
                bits, lng_lo = (bits << 1) | 1, mid
            else:
                bits, lng_hi = bits << 1, mid
        else:
            mid = (lat_lo + lat_hi) / 2
            if lat >= mid:
                bits, lat_lo = (bits << 1) | 1, mid
            else:
                bits, lat_hi = bits << 1, mid
        even = not even
        bit_count += 1
        if bit_count == 5:
            out.append(BASE32[bits])
            bits, bit_count = 0, 0
    return "".join(out)


def decode(cell: str) -> Box:
    """The bounding box of a cell."""
    if not cell or any(c not in _INDEX for c in cell):
        raise ValueError("not a geohash")
    lat_lo, lat_hi, lng_lo, lng_hi = -90.0, 90.0, -180.0, 180.0
    even = True
    for c in cell:
        value = _INDEX[c]
        for shift in range(4, -1, -1):
            bit = (value >> shift) & 1
            if even:
                mid = (lng_lo + lng_hi) / 2
                lng_lo, lng_hi = (mid, lng_hi) if bit else (lng_lo, mid)
            else:
                mid = (lat_lo + lat_hi) / 2
                lat_lo, lat_hi = (mid, lat_hi) if bit else (lat_lo, mid)
            even = not even
    return Box(lat_lo, lat_hi, lng_lo, lng_hi)


def neighbours(cell: str) -> list[str]:
    """The 8 cells around `cell` (N, NE, E, SE, S, SW, W, NW), same precision. Longitude wraps; latitude clamps."""
    box = decode(cell)
    lat, lng = box.centre
    dlat, dlng = box.lat_max - box.lat_min, box.lng_max - box.lng_min
    out = []
    for dy, dx in ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)):
        nlat = min(max(lat + dy * dlat, -90.0), 90.0)
        nlng = (lng + dx * dlng + 180.0) % 360.0 - 180.0
        out.append(encode(nlat, nlng, len(cell)))
    return out


def precision_for(radius_m: float, lat: float) -> int:
    """The LONGEST precision whose cell is at least `radius_m` in both directions at this latitude (min 1)."""
    for p in range(12, 0, -1):
        box = decode(encode(lat, 0.0, p))
        height_m = (box.lat_max - box.lat_min) * _EARTH_M_PER_DEG_LAT
        width_m = (box.lng_max - box.lng_min) * _EARTH_M_PER_DEG_LAT * math.cos(math.radians(lat))
        if min(height_m, width_m) >= radius_m:
            return p
    return 1


def cells_within(lat: float, lng: float, radius_m: float) -> tuple[int, list[str]]:
    """
    (precision, cells) such that EVERY point within `radius_m` of (lat, lng) lies in one of the cells: the point's own
    cell + its 8 neighbours at a precision whose cells are at least `radius_m` wide. A superset (a pre-filter).
    """
    p = precision_for(radius_m, lat)
    own = encode(lat, lng, p)
    return p, sorted({own, *neighbours(own)})
