"""Kinematic drone simulator implementing ``DroneAdapter`` (SIMULATION ONLY).

Model and simplifications (documented so nobody mistakes this for flight physics):
- Constant ground speed between waypoints; take-off, climb, and landing are instantaneous.
- Battery drains linearly with airborne time (``100% / max_flight_time_sec``), scaled by
  ``drain_multiplier`` to emulate wind or payload. Charging is linear while docked.
- Simulated time advances only through ``wait()``, so tests run instantly and repeatably.
- Faults can be injected immediately (``inject``) or scheduled by flight time.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from surveillance.core.geometry import bearing_deg, haversine_m
from surveillance.drones.adapter import DroneAdapter, FlightPhase
from surveillance.schemas.drone import Drone, PatrolMission, TelemetrySample, Waypoint

_FAULT_FIELDS = {"connectivity_ok", "gps_fix", "camera_ok", "warnings", "drain_multiplier"}


class SimulatedDroneAdapter(DroneAdapter):
    """Deterministic simulated quadcopter that starts docked at the drone's home position."""

    def __init__(
        self,
        drone: Drone,
        start_time: datetime | None = None,
        battery_pct: float = 100.0,
        drain_multiplier: float = 1.0,
        charge_full_sec: float = 3600.0,
        scheduled_faults: dict[float, dict[str, Any]] | None = None,
        realtime_speedup: float | None = None,
    ) -> None:
        """``realtime_speedup``: if set, ``wait()`` also sleeps ``seconds / speedup`` of real
        time so a live dashboard can watch the flight. Tests leave it unset (instant)."""
        self.drone = drone
        self.realtime_speedup = realtime_speedup
        self.clock = start_time or datetime.now(UTC)
        self.battery_pct = battery_pct
        self.drain_multiplier = drain_multiplier
        self.charge_full_sec = charge_full_sec
        self.lat, self.lon = drone.home_lat, drone.home_lon
        self.altitude_m = 0.0
        self.heading_deg = 0.0
        self.connectivity_ok = True
        self.gps_fix = True
        self.camera_ok = True
        self.warnings: list[str] = []

        self._phase = FlightPhase.DOCKED
        self._mission: PatrolMission | None = None
        self._route: list[Waypoint] = []
        self._reached = 0
        self._hover_left = 0.0
        self._moving = False
        self._flight_sec = 0.0
        self._pending_faults = sorted((scheduled_faults or {}).items())

    # ------------------------------------------------------------------ DroneAdapter

    @property
    def is_simulated(self) -> bool:
        return True

    @property
    def phase(self) -> FlightPhase:
        return self._phase

    @property
    def waypoints_reached(self) -> int:
        return self._reached

    def read_telemetry(self) -> TelemetrySample:
        docked = self._phase == FlightPhase.DOCKED
        caps = self.drone.capabilities
        est_remaining = int(
            self.battery_pct / 100.0 * caps.max_flight_time_sec / self.drain_multiplier
        )
        if docked:
            charging = "full" if self.battery_pct >= 100.0 else "charging"
        else:
            charging = "discharging"
        heading = self.heading_deg if self.heading_deg < 360.0 else 0.0
        return TelemetrySample(
            time=self.clock,
            drone_id=self.drone.id,
            mission_id=self._mission.id if self._mission and not docked else None,
            lat=self.lat,
            lon=self.lon,
            altitude_m=self.altitude_m,
            speed_mps=self._mission.speed_mps if self._moving and self._mission else 0.0,
            heading_deg=heading,
            battery_pct=round(self.battery_pct, 2),
            est_remaining_sec=max(0, est_remaining),
            flight_duration_sec=int(self._flight_sec),
            camera_ok=self.camera_ok,
            connectivity_ok=self.connectivity_ok,
            gps_fix=self.gps_fix,
            charging_state=charging,
            docking_state="docked" if docked else "undocked",
            warnings=list(self.warnings),
            extra={"simulated": True, "phase": self._phase.value},
        )

    def upload_mission(self, mission: PatrolMission) -> None:
        if self._phase != FlightPhase.DOCKED:
            raise RuntimeError("Missions can only be uploaded while docked.")
        self._mission = mission
        self._route = list(mission.remaining_waypoints)
        self._reached = 0

    def start_mission(self) -> None:
        if self._mission is None or not self._route:
            raise RuntimeError("No mission uploaded.")
        if self._phase != FlightPhase.DOCKED:
            raise RuntimeError("Drone must be docked to start a mission.")
        self._phase = FlightPhase.PATROLLING
        self.altitude_m = self._mission.altitude_m
        self._flight_sec = 0.0
        self._hover_left = 0.0

    def return_to_home(self) -> None:
        if self._phase == FlightPhase.PATROLLING:
            self._phase = FlightPhase.RETURNING
            self._hover_left = 0.0

    def land(self) -> None:
        if self._phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
            self._phase = FlightPhase.LANDED_AWAY
            self.altitude_m = 0.0
            self._moving = False

    def wait(self, seconds: float) -> None:
        if self.realtime_speedup:
            time.sleep(seconds / self.realtime_speedup)
        self.clock += timedelta(seconds=seconds)
        if self._phase == FlightPhase.DOCKED:
            self.battery_pct = min(100.0, self.battery_pct + 100.0 * seconds / self.charge_full_sec)
            return
        if self._phase == FlightPhase.LANDED_AWAY:
            return

        self._flight_sec += seconds
        self._apply_scheduled_faults()
        drain = (
            100.0 * seconds / self.drone.capabilities.max_flight_time_sec * self.drain_multiplier
        )
        self.battery_pct = max(0.0, self.battery_pct - drain)
        if self.battery_pct <= 0.0:
            self.land()  # flight controller forced landing on a depleted battery
            return
        self._advance(seconds)

    def catch_up_to(self, now: datetime) -> None:
        """While docked, advance simulated time to ``now`` so the battery keeps charging."""
        if self._phase == FlightPhase.DOCKED and now > self.clock:
            speedup, self.realtime_speedup = self.realtime_speedup, None
            try:
                self.wait((now - self.clock).total_seconds())
            finally:
                self.realtime_speedup = speedup

    # ------------------------------------------------------------------ fault injection

    def inject(self, **changes: Any) -> None:
        """Apply faults now, e.g. ``inject(connectivity_ok=False)``."""
        unknown = set(changes) - _FAULT_FIELDS
        if unknown:
            raise ValueError(f"Unknown fault field(s): {sorted(unknown)}")
        for key, value in changes.items():
            setattr(self, key, list(value) if key == "warnings" else value)

    # ------------------------------------------------------------------ kinematics

    def _apply_scheduled_faults(self) -> None:
        while self._pending_faults and self._pending_faults[0][0] <= self._flight_sec:
            _, changes = self._pending_faults.pop(0)
            self.inject(**changes)

    def _advance(self, seconds: float) -> None:
        assert self._mission is not None
        speed = self._mission.speed_mps
        time_left = seconds
        self._moving = False
        while time_left > 1e-9 and self._phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
            if self._hover_left > 0:
                used = min(self._hover_left, time_left)
                self._hover_left -= used
                time_left -= used
                continue

            target = self._current_target()
            distance = haversine_m(self.lat, self.lon, *target)
            if distance > 0.01:
                self.heading_deg = bearing_deg(self.lat, self.lon, *target)
            needed = distance / speed
            self._moving = True
            if needed <= time_left:
                self.lat, self.lon = target
                time_left -= needed
                self._arrive()
            else:
                frac = time_left / needed
                self.lat += (target[0] - self.lat) * frac
                self.lon += (target[1] - self.lon) * frac
                time_left = 0.0

    def _current_target(self) -> tuple[float, float]:
        if self._phase == FlightPhase.PATROLLING:
            wp = self._route[self._reached]
            return wp.lat, wp.lon
        return self.drone.home_lat, self.drone.home_lon

    def _arrive(self) -> None:
        if self._phase == FlightPhase.PATROLLING:
            self._hover_left = self._route[self._reached].hover_sec
            self._reached += 1
            if self._reached >= len(self._route):
                self._phase = FlightPhase.RETURNING
        else:
            self._phase = FlightPhase.DOCKED
            self.altitude_m = 0.0
            self._moving = False
