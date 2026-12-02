"""
PURPOSE:    GeoJSON <-> PostGIS helpers: validated Polygon input, WKT/EWKT builders, point construction.
LAYER:      modules / outlets
DEPENDS ON: pydantic
USED BY:    outlets schemas/service (zones), customer endpoints (lat/lng points), seed_bulk

RULE: coordinates are [longitude, latitude] (GeoJSON order), WGS84. Shape checks happen here (closed ring,
      >= 4 positions, ranges); self-intersection and other topology checks run in Postgres (ST_IsValid), which is
      authoritative.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Position = tuple[float, float]


class GeoJsonPolygon(BaseModel):
    """GeoJSON Polygon: outer ring only (holes are not supported for delivery zones)."""

    type: Literal["Polygon"]
    coordinates: list[list[Position]] = Field(
        min_length=1,
        max_length=1,
        description="[[[lng, lat], ...]]: one closed outer ring, first position == last",
        examples=[[[[77.59, 12.96], [77.63, 12.96], [77.63, 12.99], [77.59, 12.99], [77.59, 12.96]]]],
    )

    @field_validator("coordinates")
    @classmethod
    def _ring(cls, value: list[list[Position]]) -> list[list[Position]]:
        ring = value[0]
        if len(ring) < 4:
            raise ValueError("a ring needs at least 4 positions")
        if len(ring) > 2000:
            raise ValueError("a ring may have at most 2000 positions")
        if ring[0] != ring[-1]:
            raise ValueError("the ring must be closed (first position == last position)")
        for lng, lat in ring:
            if not (-180 <= lng <= 180 and -90 <= lat <= 90):
                raise ValueError("longitude must be in [-180, 180] and latitude in [-90, 90]")
        return value

    def to_wkt(self) -> str:
        """`POLYGON((lng lat, ...))` (SRID applied by the caller)."""
        return "POLYGON((" + ", ".join(f"{lng} {lat}" for lng, lat in self.coordinates[0]) + "))"


def point_ewkt(lat: float, lng: float) -> str:
    """EWKT for a WGS84 point (accepted by geography columns)."""
    return f"SRID=4326;POINT({lng} {lat})"
