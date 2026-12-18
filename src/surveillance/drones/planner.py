"""Deterministic patrol planning: zone selection, coverage waypoints, ordering, and budgeting.

The planner is pure: it reads configuration objects and returns a ``PatrolPlan``. It never
talks to a drone or the database, which keeps it easy to test and to reuse from the API,
the scheduler, and the agent tools. Every plan still has to pass ``SafetyValidator``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from surveillance.core.geometry import LocalProjection, haversine_m, point_in_polygon
from surveillance.drones.limits import FlightLimits
from surveillance.schemas.drone import Drone, TriggerType, Waypoint
from surveillance.schemas.property import MonitoringZone, Property, ZoneType

LatLon = tuple[float, float]

DEFAULT_ZONE_PRIORITY: dict[ZoneType, int] = {
    ZoneType.RESTRICTED: 1,
    ZoneType.SENSITIVE: 2,
    ZoneType.ENTRY_EXIT: 3,
    ZoneType.PARKING: 4,
    ZoneType.GENERAL: 5,
}


class CoverageMode(StrEnum):
    """How a zone is covered. Set per zone with ``rules_config["coverage"]``."""

    AREA = "area"  # back-and-forth sweep so the camera footprint covers the whole zone
    PERIMETER = "perimeter"  # fly along the zone boundary (slightly inset)
    CENTROID = "centroid"  # single observation point at the zone centre


@dataclass(frozen=True)
class PlanningPolicy:
    """Tunable planning parameters."""

    hover_sec_per_zone: float = 5.0
    camera_overlap: float = 0.3  # fraction of footprint shared by adjacent sweep lines
    default_coverage: CoverageMode = CoverageMode.AREA
    zone_priority: Mapping[ZoneType, int] = field(
        default_factory=lambda: dict(DEFAULT_ZONE_PRIORITY)
    )


@dataclass
class PatrolPlan:
    """Result of planning. ``deferred_zone_ids`` did not fit this sortie's battery budget."""

    property_id: UUID
    drone_id: UUID
    trigger_type: TriggerType
    altitude_m: float
    speed_mps: float
    waypoints: list[Waypoint]
    zone_ids: list[UUID]
    deferred_zone_ids: list[UUID]
    excluded_zone_ids: list[UUID]
    estimated_distance_m: float
    estimated_duration_sec: float
    usable_flight_sec: float
    notes: list[str]

    @property
    def requires_additional_sortie(self) -> bool:
        """True when some selected zones need another sortie or another drone."""
        return bool(self.deferred_zone_ids)

    def summary(self) -> dict[str, Any]:
        """JSON-serializable summary stored with the mission."""
        return {
            "estimated_distance_m": round(self.estimated_distance_m, 1),
            "estimated_duration_sec": round(self.estimated_duration_sec, 1),
            "usable_flight_sec": round(self.usable_flight_sec, 1),
            "deferred_zone_ids": [str(z) for z in self.deferred_zone_ids],
            "excluded_zone_ids": [str(z) for z in self.excluded_zone_ids],
            "requires_additional_sortie": self.requires_additional_sortie,
            "notes": list(self.notes),
        }


def estimate_route(
    home: LatLon, waypoints: Sequence[Waypoint], speed_mps: float
) -> tuple[float, float]:
    """Return (distance_m, duration_sec) for home -> waypoints -> home, including hovers."""
    points = [home, *[(w.lat, w.lon) for w in waypoints], home]
    distance = sum(
        haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(points, points[1:], strict=False)
    )
    duration = distance / speed_mps + sum(w.hover_sec for w in waypoints)
    return distance, duration


class PatrolPlanner:
    """Builds battery-feasible, geofenced, non-redundant patrol plans."""

    def __init__(self, limits: FlightLimits, policy: PlanningPolicy | None = None) -> None:
        self.limits = limits
        self.policy = policy or PlanningPolicy()

    # ------------------------------------------------------------------ public API

    def plan(
        self,
        prop: Property,
        zones: Sequence[MonitoringZone],
        drone: Drone,
        trigger_type: TriggerType,
        target_zone_ids: Iterable[UUID] | None = None,
        battery_pct: float = 100.0,
        skip_zone_ids: Iterable[UUID] = (),
        est_remaining_sec: float | None = None,
    ) -> PatrolPlan:
        """Plan one sortie for ``drone`` starting and ending at its home/dock position.

        ``battery_pct`` and ``est_remaining_sec`` come from the latest telemetry; the more
        conservative of the two sets the battery budget.
        """
        notes: list[str] = []
        caps = drone.capabilities
        altitude, speed = self._flight_parameters(prop, drone, notes)
        usable_sec = self.limits.usable_flight_sec(caps, battery_pct, est_remaining_sec)
        spacing = self.sweep_spacing_m(altitude, caps.camera_hfov_deg)
        home: LatLon = (drone.home_lat, drone.home_lon)

        skip = set(skip_zone_ids)
        excluded: list[UUID] = []
        candidates: list[MonitoringZone] = []
        for zone in self._select_zones(zones, trigger_type, target_zone_ids):
            if zone.id in skip:
                excluded.append(zone.id)
                notes.append(f"Zone '{zone.name}' skipped: covered recently.")
            else:
                candidates.append(zone)

        accepted_points: list[LatLon] = []
        waypoints: list[Waypoint] = []
        covered: list[UUID] = []
        deferred: list[UUID] = []
        position = home
        travel_m = 0.0
        hover_sec = 0.0

        for zone in self._order_zones(candidates, home, trigger_type, target_zone_ids):
            raw = self.zone_coverage_points(zone, altitude, caps.camera_hfov_deg)
            inside = [pt for pt in raw if prop.boundary.contains(pt[0], pt[1])]
            if not inside:
                excluded.append(zone.id)
                notes.append(f"Zone '{zone.name}' excluded: it lies outside the property geofence.")
                continue
            if len(inside) < len(raw):
                notes.append(
                    f"Zone '{zone.name}': {len(raw) - len(inside)} waypoint(s) outside the "
                    "property geofence were dropped."
                )

            new_points = [
                pt
                for pt in inside
                if all(haversine_m(*pt, *seen) > spacing / 2 for seen in accepted_points)
            ]
            if not new_points:
                covered.append(zone.id)
                notes.append(f"Zone '{zone.name}' is already covered by earlier waypoints.")
                continue

            if _dist(position, new_points[-1]) < _dist(position, new_points[0]):
                new_points.reverse()

            zone_travel = _dist(position, new_points[0]) + _polyline_m(new_points)
            zone_hover = self.policy.hover_sec_per_zone
            total_sec = (
                (travel_m + zone_travel + _dist(new_points[-1], home)) / speed
                + hover_sec
                + zone_hover
            )
            if total_sec > usable_sec:
                deferred.append(zone.id)
                notes.append(
                    f"Zone '{zone.name}' deferred: needs {total_sec:.0f}s total but only "
                    f"{usable_sec:.0f}s usable flight time is available."
                )
                continue

            for i, (lat, lon) in enumerate(new_points):
                waypoints.append(
                    Waypoint(
                        lat=lat, lon=lon, zone_id=zone.id, hover_sec=zone_hover if i == 0 else 0.0
                    )
                )
            accepted_points.extend(new_points)
            covered.append(zone.id)
            travel_m += zone_travel
            hover_sec += zone_hover
            position = new_points[-1]

        distance, duration = estimate_route(home, waypoints, speed)
        if deferred:
            notes.append(
                f"{len(deferred)} zone(s) need another sortie or an additional drone for full "
                "coverage."
            )
        return PatrolPlan(
            property_id=prop.id,
            drone_id=drone.id,
            trigger_type=trigger_type,
            altitude_m=altitude,
            speed_mps=speed,
            waypoints=waypoints,
            zone_ids=covered,
            deferred_zone_ids=deferred,
            excluded_zone_ids=excluded,
            estimated_distance_m=distance,
            estimated_duration_sec=duration,
            usable_flight_sec=usable_sec,
            notes=notes,
        )

    def sweep_spacing_m(self, altitude_m: float, camera_hfov_deg: float) -> float:
        """Distance between sweep lines so adjacent camera footprints overlap as configured."""
        footprint = 2.0 * altitude_m * math.tan(math.radians(camera_hfov_deg) / 2.0)
        return max(1.0, footprint * (1.0 - self.policy.camera_overlap))

    def zone_coverage_points(
        self, zone: MonitoringZone, altitude_m: float, camera_hfov_deg: float
    ) -> list[LatLon]:
        """Coverage waypoints for one zone as (lat, lon), in flying order."""
        mode = CoverageMode(zone.rules_config.get("coverage", self.policy.default_coverage))
        c_lat, c_lon = zone.polygon.centroid()
        proj = LocalProjection(c_lat, c_lon)
        ring_xy = [proj.to_xy(lat, lon) for lon, lat in zone.polygon.outer_ring()]
        spacing = self.sweep_spacing_m(altitude_m, camera_hfov_deg)

        if mode == CoverageMode.CENTROID:
            xy = [(0.0, 0.0)]
        elif mode == CoverageMode.PERIMETER:
            xy = _inset_ring(ring_xy, spacing / 2)
        else:
            xy = _area_sweep(ring_xy, spacing)
        return [proj.to_latlon(x, y) for x, y in xy]

    # ------------------------------------------------------------------ helpers

    def _flight_parameters(
        self, prop: Property, drone: Drone, notes: list[str]
    ) -> tuple[float, float]:
        caps = drone.capabilities
        max_alt = self.limits.max_altitude_for(caps)
        altitude = min(max(prop.schedule.altitude_m, self.limits.min_flight_altitude_m), max_alt)
        if altitude != prop.schedule.altitude_m:
            notes.append(
                f"Altitude clamped from {prop.schedule.altitude_m:.1f}m to {altitude:.1f}m "
                "to respect site and drone limits."
            )
        speed = min(prop.schedule.speed_mps, caps.max_speed_mps)
        if speed != prop.schedule.speed_mps:
            notes.append(
                f"Speed clamped from {prop.schedule.speed_mps:.1f}m/s to {speed:.1f}m/s "
                "(drone limit)."
            )
        return altitude, speed

    def _select_zones(
        self,
        zones: Sequence[MonitoringZone],
        trigger_type: TriggerType,
        target_zone_ids: Iterable[UUID] | None,
    ) -> list[MonitoringZone]:
        by_id = {z.id: z for z in zones}
        targets = list(dict.fromkeys(target_zone_ids or []))  # de-duplicate, keep order
        unknown = [str(t) for t in targets if t not in by_id]
        if unknown:
            raise ValueError(f"Unknown zone id(s) for this property: {', '.join(unknown)}")

        if trigger_type == TriggerType.SCHEDULED:
            return [by_id[t] for t in targets] if targets else list(zones)
        if not targets:
            raise ValueError(f"A {trigger_type.value} patrol requires target zone ids.")
        if trigger_type == TriggerType.MANUAL:
            return [by_id[t] for t in targets]
        # EVENT: the triggering zone(s) first, then entry/exit points to observe arrivals/exits.
        extra = [z for z in zones if z.zone_type == ZoneType.ENTRY_EXIT and z.id not in targets]
        return [by_id[t] for t in targets] + extra

    def _order_zones(
        self,
        zones: list[MonitoringZone],
        home: LatLon,
        trigger_type: TriggerType,
        target_zone_ids: Iterable[UUID] | None,
    ) -> list[MonitoringZone]:
        """Order by priority tier, then nearest-neighbour within each tier."""
        targets = set(target_zone_ids or [])

        def tier(z: MonitoringZone) -> int:
            if trigger_type == TriggerType.EVENT and z.id in targets:
                return 0
            return self.policy.zone_priority.get(z.zone_type, max(DEFAULT_ZONE_PRIORITY.values()))

        ordered: list[MonitoringZone] = []
        position = home
        for t in sorted({tier(z) for z in zones}):
            remaining = [z for z in zones if tier(z) == t]
            while remaining:
                nearest = min(remaining, key=lambda z: _dist(position, z.polygon.centroid()))
                ordered.append(nearest)
                remaining.remove(nearest)
                position = nearest.polygon.centroid()
        return ordered


# ---------------------------------------------------------------------- geometry helpers


def _dist(a: LatLon, b: LatLon) -> float:
    return haversine_m(a[0], a[1], b[0], b[1])


def _polyline_m(points: Sequence[LatLon]) -> float:
    return sum(_dist(a, b) for a, b in zip(points, points[1:], strict=False))


def _area_sweep(ring_xy: list[tuple[float, float]], spacing: float) -> list[tuple[float, float]]:
    """Boustrophedon sweep: parallel east-west lines clipped to the polygon.

    Each line is sampled finely; consecutive inside samples form a segment whose endpoints
    become waypoints. This also handles concave zones (one segment per inside run).
    """
    xs = [p[0] for p in ring_xy]
    ys = [p[1] for p in ring_xy]
    min_x, max_x, min_y, max_y = min(xs), max(xs), min(ys), max(ys)
    n_rows = max(1, math.ceil((max_y - min_y) / spacing))
    row_gap = (max_y - min_y) / n_rows
    n_samples = max(2, math.ceil((max_x - min_x) / max(1.0, spacing / 4)))
    col_gap = (max_x - min_x) / n_samples

    points: list[tuple[float, float]] = []
    for row in range(n_rows):
        y = min_y + (row + 0.5) * row_gap
        row_points: list[tuple[float, float]] = []
        run_start: float | None = None
        last_inside: float | None = None
        for k in range(n_samples):
            x = min_x + (k + 0.5) * col_gap
            if point_in_polygon(x, y, ring_xy):
                if run_start is None:
                    run_start = x
                last_inside = x
            elif run_start is not None and last_inside is not None:
                row_points.extend(_segment(run_start, last_inside, y))
                run_start = None
        if run_start is not None and last_inside is not None:
            row_points.extend(_segment(run_start, last_inside, y))
        if row % 2 == 1:
            row_points.reverse()
        points.extend(row_points)

    if not points:
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        points = [(cx, cy)]
    return points


def _segment(x_start: float, x_end: float, y: float) -> list[tuple[float, float]]:
    return [(x_start, y)] if math.isclose(x_start, x_end) else [(x_start, y), (x_end, y)]


def _inset_ring(ring_xy: list[tuple[float, float]], inset_m: float) -> list[tuple[float, float]]:
    """Move each vertex toward the centroid so perimeter waypoints sit inside the zone."""
    cx = sum(p[0] for p in ring_xy) / len(ring_xy)
    cy = sum(p[1] for p in ring_xy) / len(ring_xy)
    out: list[tuple[float, float]] = []
    for x, y in ring_xy:
        d = math.hypot(x - cx, y - cy)
        if d == 0:
            out.append((x, y))
            continue
        step = min(inset_m, 0.25 * d)
        out.append((x - (x - cx) * step / d, y - (y - cy) * step / d))
    out.append(out[0])  # close the loop so the drone returns to its starting corner
    return out
