"""Small, dependency-free geometry helpers shared by vision privacy masking and patrol planning.

Geographic coordinates follow GeoJSON order where noted: ``(lon, lat)``.
Distances are in metres. The local projection is an equirectangular approximation that is
accurate to well under 1% over property-sized areas (a few kilometres).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

EARTH_RADIUS_M = 6_371_000.0

Point = tuple[float, float]


def point_in_polygon(x: float, y: float, ring: Sequence[Point]) -> bool:
    """Ray-casting point-in-polygon test for a single ring of (x, y) vertices."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y):
            x_cross = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
            if x < x_cross:
                inside = not inside
        j = i
    return inside


def segment_leaves_polygon(a: Point, b: Point, ring: Sequence[Point]) -> bool:
    """True if the straight line between two inside points crosses out of the ring.

    Needed for concave rings, where both ends can be inside while the path between is not.
    """

    def side(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    for c, d in zip(ring, [*ring[1:], ring[0]], strict=True):
        if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
            return True
    return not point_in_polygon((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, ring)


def open_ring(ring: Sequence[Point]) -> list[Point]:
    """Return the ring without the duplicated closing vertex (GeoJSON rings are closed)."""
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    return pts


def ring_centroid(ring: Sequence[Point]) -> Point:
    """Vertex-average centroid of a ring (adequate for small, roughly convex zones)."""
    pts = open_ring(ring)
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two WGS84 points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial compass bearing (0 = north, clockwise) from point 1 to point 2, in [0, 360)."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlmb = math.radians(lon2 - lon1)
    x = math.sin(dlmb) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlmb)
    return math.degrees(math.atan2(x, y)) % 360.0


def path_length_m(points: Sequence[tuple[float, float]]) -> float:
    """Total length in metres of a path given as (lat, lon) points."""
    return sum(
        haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(points, points[1:], strict=False)
    )


class LocalProjection:
    """Equirectangular projection between (lat, lon) and local (x east, y north) metres."""

    def __init__(self, origin_lat: float, origin_lon: float) -> None:
        self.origin_lat = origin_lat
        self.origin_lon = origin_lon
        self._m_per_deg_lat = math.pi * EARTH_RADIUS_M / 180.0
        self._m_per_deg_lon = self._m_per_deg_lat * math.cos(math.radians(origin_lat))

    def to_xy(self, lat: float, lon: float) -> Point:
        return (
            (lon - self.origin_lon) * self._m_per_deg_lon,
            (lat - self.origin_lat) * self._m_per_deg_lat,
        )

    def to_latlon(self, x: float, y: float) -> tuple[float, float]:
        return (
            self.origin_lat + y / self._m_per_deg_lat,
            self.origin_lon + x / self._m_per_deg_lon,
        )
