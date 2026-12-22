"""Deterministic flight-safety rules: pre-flight mission validation and in-flight assessment.

No LLM output is involved here. Every decision is a fixed rule over telemetry, drone
capabilities, site limits, and the property geofence, and every rule that fires produces a
human-readable reason that is logged with the mission.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from surveillance.core.geometry import haversine_m, segment_leaves_polygon
from surveillance.core.timeutil import ensure_utc
from surveillance.drones.limits import FlightLimits
from surveillance.drones.planner import estimate_route
from surveillance.schemas.drone import (
    Drone,
    DroneStatus,
    PatrolMission,
    TelemetrySample,
    Waypoint,
)
from surveillance.schemas.property import GeoPolygon, Property

DOCKED = "docked"


class FlightAction(StrEnum):
    """Action required by the safety rules for the current telemetry sample."""

    GROUNDED = "grounded"  # drone is docked/on the ground; no in-flight action applies
    CONTINUE = "continue"
    RETURN_TO_HOME = "return_to_home"
    LAND_IMMEDIATELY = "land_immediately"


@dataclass
class SafetyReport:
    """Pre-flight validation result. A mission may only fly when ``approved`` is True."""

    approved: bool
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    estimated_duration_sec: float = 0.0
    usable_flight_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EnduranceAssessment:
    """In-flight assessment answering the four operational questions.

    1. ``continue_for_sec``: how long the drone can keep patrolling before it must turn home.
    2. ``battery_sufficient`` / ``deficit_sec``: whether the battery covers the remaining patrol.
    3. ``rth_due_at``: when it should start returning to its dock.
    4. ``needs_additional_drone``: whether another drone is required to finish coverage.
    """

    action: FlightAction
    reasons: list[str]
    warnings: list[str]
    battery_pct: float
    usable_remaining_sec: float
    return_to_home_sec: float
    remaining_mission_sec: float
    battery_sufficient: bool
    deficit_sec: float
    continue_for_sec: float
    rth_due_at: datetime
    needs_additional_drone: bool
    telemetry_time: datetime

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["rth_due_at"] = self.rth_due_at.isoformat()
        data["telemetry_time"] = self.telemetry_time.isoformat()
        for key in (
            "usable_remaining_sec",
            "return_to_home_sec",
            "remaining_mission_sec",
            "deficit_sec",
            "continue_for_sec",
        ):
            data[key] = round(data[key], 1)
        return data


class SafetyValidator:
    """Applies site limits, drone capabilities, geofence, health, and endurance rules."""

    #: Telemetry older than this is treated as a degraded link.
    STALE_TELEMETRY_SEC = 10.0
    _PREFLIGHT_READY = {DroneStatus.IDLE, DroneStatus.CHARGING}

    def __init__(self, limits: FlightLimits) -> None:
        self.limits = limits

    def validate_mission(
        self,
        mission: PatrolMission,
        drone: Drone,
        prop: Property,
        telemetry: TelemetrySample | None,
    ) -> SafetyReport:
        """Pre-flight check of the mission's remaining waypoints. Never raises; reports."""
        caps = drone.capabilities
        violations: list[str] = []
        warnings: list[str] = []
        remaining = mission.remaining_waypoints

        if mission.property_id != prop.id or drone.property_id != prop.id:
            violations.append("Mission, drone, and property do not belong together.")
        if mission.drone_id != drone.id:
            violations.append("Mission is assigned to a different drone.")
        if not remaining:
            violations.append("Mission has no remaining waypoints.")

        max_alt = self.limits.max_altitude_for(caps)
        if not self.limits.min_flight_altitude_m <= mission.altitude_m <= max_alt:
            violations.append(
                f"Altitude {mission.altitude_m:.1f}m outside allowed range "
                f"{self.limits.min_flight_altitude_m:.1f}-{max_alt:.1f}m."
            )
        if not 0 < mission.speed_mps <= caps.max_speed_mps:
            violations.append(
                f"Speed {mission.speed_mps:.1f}m/s exceeds drone limit {caps.max_speed_mps:.1f}m/s."
            )

        if not prop.boundary.contains(drone.home_lat, drone.home_lon):
            violations.append("Drone home/dock position is outside the property geofence.")
        outside = [i for i, w in enumerate(remaining) if not prop.boundary.contains(w.lat, w.lon)]
        if outside:
            violations.append(f"{len(outside)} waypoint(s) lie outside the property geofence.")
        elif prop.boundary.contains(drone.home_lat, drone.home_lon):
            ring = prop.boundary.outer_ring()
            home = (drone.home_lon, drone.home_lat)
            points = [(w.lon, w.lat) for w in remaining]
            path = [home, *points, home]
            legs = sum(
                segment_leaves_polygon(a, b, ring)
                for a, b in zip(path, path[1:], strict=False)
                if a != b
            )
            if legs:
                violations.append(f"{legs} flight leg(s) cross outside the property geofence.")
            returns = sum(segment_leaves_polygon(p, home, ring) for p in points if p != home)
            if returns:
                warnings.append(
                    f"A direct return home from {returns} waypoint(s) would cross outside the "
                    "property geofence."
                )

        if drone.status not in self._PREFLIGHT_READY:
            violations.append(
                f"Drone status is '{drone.status.value}'; it must be idle or charging."
            )

        _, duration = estimate_route((drone.home_lat, drone.home_lon), remaining, mission.speed_mps)
        usable = 0.0
        if telemetry is None:
            violations.append("No telemetry available: battery and health cannot be verified.")
        else:
            violations.extend(self._health_violations(telemetry))
            usable = self.limits.usable_flight_sec(
                caps, telemetry.battery_pct, telemetry.est_remaining_sec
            )
            if duration > usable:
                violations.append(
                    f"Insufficient battery: mission needs {duration:.0f}s but only "
                    f"{usable:.0f}s usable at {telemetry.battery_pct:.0f}% "
                    f"(deficit {duration - usable:.0f}s)."
                )
            elif duration > 0.8 * usable:
                warnings.append("Mission uses more than 80% of usable flight time.")

        return SafetyReport(
            approved=not violations,
            violations=violations,
            warnings=warnings,
            estimated_duration_sec=round(duration, 1),
            usable_flight_sec=round(usable, 1),
        )

    def assess(
        self,
        sample: TelemetrySample,
        drone: Drone,
        remaining_waypoints: Sequence[Waypoint],
        speed_mps: float,
        boundary: GeoPolygon | None = None,
        now: datetime | None = None,
        silent_sec: float = 0.0,
    ) -> EnduranceAssessment:
        """Evaluate one telemetry sample. Rules are checked in strict priority order.

        ``silent_sec``: how long the supervisor of a live flight has waited without a new
        sample. Beyond ``STALE_TELEMETRY_SEC`` the link counts as lost and the drone returns.
        """
        caps = drone.capabilities
        home = (drone.home_lat, drone.home_lon)
        pos = (sample.lat, sample.lon)
        speed = max(speed_mps, 0.1)

        rth_sec = haversine_m(*pos, *home) / speed
        usable = max(0.0, sample.est_remaining_sec - self.limits.reserve_sec_for(caps))
        path = [pos, *[(w.lat, w.lon) for w in remaining_waypoints], home]
        path_m = sum(haversine_m(*a, *b) for a, b in zip(path, path[1:], strict=False))
        remaining_sec = path_m / speed + sum(w.hover_sec for w in remaining_waypoints)
        continue_for = max(0.0, usable - rth_sec)
        sufficient = usable >= remaining_sec

        warnings: list[str] = []
        if now is not None:
            age = (ensure_utc(now) - ensure_utc(sample.time)).total_seconds()
            if age > self.STALE_TELEMETRY_SEC:
                warnings.append(f"TELEMETRY_STALE: last sample is {age:.0f}s old.")

        reasons: list[str] = []
        if sample.docking_state == DOCKED:
            action = FlightAction.GROUNDED
        elif not sample.gps_fix:
            action = FlightAction.LAND_IMMEDIATELY
            reasons.append("GPS fix lost: position-based return is unreliable; land in place.")
        elif sample.est_remaining_sec < rth_sec:
            action = FlightAction.LAND_IMMEDIATELY
            reasons.append(
                f"Not enough energy to reach home ({sample.est_remaining_sec}s left, "
                f"{rth_sec:.0f}s needed): land in place."
            )
        else:
            reasons = self._rth_reasons(sample, drone, boundary, continue_for, remaining_waypoints)
            if silent_sec > self.STALE_TELEMETRY_SEC:
                reasons.append(f"No new telemetry for {silent_sec:.0f}s: link treated as lost.")
            action = FlightAction.RETURN_TO_HOME if reasons else FlightAction.CONTINUE

        return EnduranceAssessment(
            action=action,
            reasons=reasons,
            warnings=warnings,
            battery_pct=sample.battery_pct,
            usable_remaining_sec=usable,
            return_to_home_sec=rth_sec,
            remaining_mission_sec=remaining_sec,
            battery_sufficient=sufficient,
            deficit_sec=max(0.0, remaining_sec - usable),
            continue_for_sec=continue_for,
            rth_due_at=ensure_utc(sample.time) + timedelta(seconds=continue_for),
            needs_additional_drone=bool(remaining_waypoints) and not sufficient,
            telemetry_time=ensure_utc(sample.time),
        )

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _health_violations(sample: TelemetrySample) -> list[str]:
        problems: list[str] = []
        if not sample.gps_fix:
            problems.append("No GPS fix.")
        if not sample.connectivity_ok:
            problems.append("Ground-link connectivity is down.")
        if not sample.camera_ok:
            problems.append("Camera/sensor fault reported.")
        if sample.warnings:
            problems.append(f"Active flight-controller warnings: {', '.join(sample.warnings)}.")
        return problems

    @staticmethod
    def _rth_reasons(
        sample: TelemetrySample,
        drone: Drone,
        boundary: GeoPolygon | None,
        continue_for: float,
        remaining_waypoints: Sequence[Waypoint],
    ) -> list[str]:
        reasons: list[str] = []
        min_pct = drone.capabilities.min_rth_battery_pct
        if sample.battery_pct <= min_pct:
            reasons.append(
                f"Battery {sample.battery_pct:.1f}% at or below RTH threshold {min_pct:.0f}%."
            )
        if not sample.connectivity_ok:
            reasons.append("Ground-link connectivity lost.")
        if not sample.camera_ok:
            reasons.append("Camera/sensor fault: surveillance sweep cannot continue.")
        if sample.warnings:
            reasons.append(f"Flight-controller warnings: {', '.join(sample.warnings)}.")
        if boundary is not None and not boundary.contains(sample.lat, sample.lon):
            reasons.append("Drone is outside the property geofence.")
        if remaining_waypoints and continue_for <= 0:
            reasons.append(
                "Energy reserve reached: remaining flight time is needed to return home."
            )
        return reasons
