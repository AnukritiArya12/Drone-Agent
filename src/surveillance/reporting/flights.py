"""Summaries of recorded flight telemetry for past or ongoing missions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from surveillance.core.geometry import haversine_m
from surveillance.schemas.drone import PatrolMission, TelemetrySample

MAX_TRACK_POINTS = 120


def downsample(samples: Sequence[TelemetrySample], max_points: int) -> list[TelemetrySample]:
    """Evenly spaced samples, always keeping the first and last."""
    if len(samples) <= max_points:
        return list(samples)
    step = (len(samples) - 1) / (max_points - 1)
    return [samples[round(i * step)] for i in range(max_points)]


def summarize_flight(
    mission: PatrolMission,
    samples: Sequence[TelemetrySample],
    max_track_points: int = MAX_TRACK_POINTS,
) -> dict[str, Any]:
    """Battery, distance, health events, and a compact track from flight-controller data."""
    base: dict[str, Any] = {
        "mission_id": str(mission.id),
        "drone_id": str(mission.drone_id),
        "status": mission.status.value,
        "trigger_type": mission.trigger_type.value,
        "waypoints_completed": mission.completed_waypoints,
        "waypoint_count": len(mission.waypoints),
        "interruption_reason": mission.interruption_reason,
        "parent_mission_id": str(mission.parent_mission_id) if mission.parent_mission_id else None,
        "telemetry_source": "flight_controller",
        "samples": len(samples),
    }
    if not samples:
        return {**base, "message": "No telemetry was recorded for this mission."}

    first, last = samples[0], samples[-1]
    distance = sum(
        haversine_m(a.lat, a.lon, b.lat, b.lon) for a, b in zip(samples, samples[1:], strict=False)
    )
    lowest = min(samples, key=lambda s: s.battery_pct)
    warnings = sorted({w for s in samples for w in s.warnings})
    return {
        **base,
        "first_sample_time": first.time.isoformat(),
        "last_sample_time": last.time.isoformat(),
        "flight_duration_sec": round((last.time - first.time).total_seconds(), 1),
        "distance_m": round(distance, 1),
        "max_altitude_m": round(max(s.altitude_m for s in samples), 1),
        "battery": {
            "start_pct": round(first.battery_pct, 2),
            "end_pct": round(last.battery_pct, 2),
            "min_pct": round(lowest.battery_pct, 2),
            "min_at": lowest.time.isoformat(),
            "used_pct": round(first.battery_pct - last.battery_pct, 2),
            "min_est_remaining_sec": min(s.est_remaining_sec for s in samples),
        },
        "health": {
            "gps_lost_samples": sum(1 for s in samples if not s.gps_fix),
            "link_lost_samples": sum(1 for s in samples if not s.connectivity_ok),
            "camera_fault_samples": sum(1 for s in samples if not s.camera_ok),
            "warnings": warnings,
        },
        "end_position": {"lat": last.lat, "lon": last.lon, "docking_state": last.docking_state},
        "track": [
            {
                "time": s.time.isoformat(),
                "lat": round(s.lat, 6),
                "lon": round(s.lon, 6),
                "altitude_m": round(s.altitude_m, 1),
                "battery_pct": round(s.battery_pct, 2),
            }
            for s in downsample(samples, max_track_points)
        ],
    }
