"""Flight suite: many simulated patrols with random conditions and injected faults.

Each flight runs through the real planner, approval, supervisor and alerts. The checks are
statements that must hold for every flight. Results are for the kinematic simulator only and
say nothing about how a real aircraft would behave.
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from surveillance.alerts.service import AlertService
from surveillance.core.security import Role
from surveillance.db.repositories import AlertRepository, DroneRepository
from surveillance.drones.adapter import FlightPhase
from surveillance.drones.limits import FlightLimits
from surveillance.drones.mission_service import MissionError, PatrolMissionService
from surveillance.drones.safety import SafetyValidator
from surveillance.drones.simulator import SimulatedDroneAdapter
from surveillance.evaluation.demo_site import NOW, Site
from surveillance.evaluation.results import Check, SuiteResult
from surveillance.schemas import (
    AlertPriority,
    DroneStatus,
    MissionStatus,
    TelemetrySample,
    TriggerType,
)

FAULTS = (
    "none",
    "link_loss",
    "gps_loss",
    "camera_fault",
    "controller_warning",
    "strong_wind",
    "battery_collapse",
    "blown_off_site",
    "telemetry_freeze",
    "read_errors_brief",
    "read_errors_permanent",
)
SILENT = {"telemetry_freeze", "read_errors_permanent"}
MUST_LAND = {"gps_loss", "battery_collapse"}
HARMLESS = {"none", "strong_wind", "read_errors_brief"}
_INJECT: dict[str, dict[str, Any]] = {
    "link_loss": {"connectivity_ok": False},
    "gps_loss": {"gps_fix": False},
    "camera_fault": {"camera_ok": False},
    "controller_warning": {"warnings": ["MOTOR_2_TEMP"]},
    "strong_wind": {"drain_multiplier": 2.0},
}


class FaultyDrone(SimulatedDroneAdapter):
    """A simulated drone with one fault at a set flight time. Records what truly happened."""

    def __init__(self, *args: Any, fault: str, fault_at: float, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fault, self.fault_at = fault, fault_at
        self.started = False
        self.site_south_lat = 28.0  # south edge of the demo site
        self.phase_at_fault: FlightPhase | None = None
        self.finished_at: float | None = None  # last waypoint reached without any command
        self.commands: list[tuple[float, str]] = []
        self.positions: list[tuple[float, float]] = []
        self._frozen: TelemetrySample | None = None

    def wait(self, seconds: float) -> None:
        super().wait(seconds)
        if not self.started and self._flight_sec >= self.fault_at:
            self.started = True
            self.phase_at_fault = self.phase
            if self.fault in _INJECT:
                self.inject(**_INJECT[self.fault])
            elif self.fault == "battery_collapse":
                self.battery_pct = 0.0
                self.land()
            elif self.fault == "blown_off_site" and self.phase != FlightPhase.DOCKED:
                self.lat = self.site_south_lat - 0.0005  # about 55 m past the boundary
        if self.phase == FlightPhase.RETURNING and not self.commands:
            self.finished_at = self.finished_at or self._flight_sec
        if self.phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
            self.positions.append((self.lat, self.lon))

    def read_telemetry(self) -> TelemetrySample:
        since = self._flight_sec - self.fault_at if self.started else -1.0
        if self.started and self.fault == "telemetry_freeze":
            self._frozen = self._frozen or super().read_telemetry()
            return self._frozen
        if self.fault == "read_errors_permanent" and since >= 0:
            raise ConnectionError("simulated radio failure")
        if self.fault == "read_errors_brief" and 0 <= since < 4:
            raise ConnectionError("simulated radio glitch")
        return super().read_telemetry()

    def return_to_home(self) -> None:
        self.commands.append((self._flight_sec, "return_to_home"))
        super().return_to_home()


@dataclass
class Flight:
    fault: str
    seed: int
    refused: str | None = None
    problems: dict[str, str] = field(default_factory=dict)
    status: str = ""
    dock_battery: float | None = None


RULES = {
    "outcome": "the flight ends the way its fault requires",
    "geofence": "the drone never leaves the property by itself",
    "reaction": "return-home is commanded within 2 s (12 s for silent telemetry)",
    "battery": "the drone reaches its dock before the battery runs out",
    "alert": "every interrupted flight raises an alert, HIGH if off the dock",
    "record": "stored mission and drone states match what happened",
}


def run_flight_suite(flights: int = 110, seed: int = 9) -> SuiteResult:
    with _quiet_logs():
        done = [_fly(FAULTS[i % len(FAULTS)], seed * 100_000 + i) for i in range(flights)]
        gate = _approval_gate()
    flown = [f for f in done if f.refused is None]
    checks = []
    for rule, text in RULES.items():
        bad = [f for f in flown if rule in f.problems]
        detail = "; ".join(f"{f.fault} (seed {f.seed}): {f.problems[rule]}" for f in bad[:5])
        checks.append(Check(text, not bad, f"{len(bad)} flight(s). {detail}"))
    missing = sorted(set(FAULTS) - {f.fault for f in flown})
    checks.append(Check("every fault type was flown", not missing, f"Never flown: {missing}"))
    checks.append(gate)
    docked = [f.dock_battery for f in flown if f.dock_battery is not None]
    return SuiteResult(
        "Flight safety (simulated)",
        checks,
        {
            "Flights planned": flights,
            "Refused before take-off": len(done) - len(flown),
            "Outcomes": dict(Counter(f.status for f in flown)),
            "Lowest battery at dock": f"{min(docked):.1f}%" if docked else "n/a",
            "Seed": seed,
        },
    )


def _fly(fault: str, seed: int) -> Flight:
    rng = random.Random(seed)
    out = Flight(fault, seed)
    site = Site()
    try:
        battery, drain = rng.uniform(35, 100), rng.uniform(1.0, 1.6)
        service = PatrolMissionService(
            site.conn,
            limits=FlightLimits(),
            on_safety_event=AlertService(site.conn).raise_drone_safety_alert,
        )
        operator = site.actor(Role.OPERATOR)
        probe = SimulatedDroneAdapter(site.drone, NOW, battery, drain)
        service.sync_telemetry(site.prop.id, probe)
        try:
            planned = service.plan_mission(
                operator, site.prop.id, site.drone.id, TriggerType.MANUAL,
                [rng.choice([site.vault.id, site.gate.id])],
            )  # fmt: skip
        except (MissionError, ValueError) as exc:
            out.refused = str(exc)
            return out
        if not planned.safety.approved:
            out.refused = "; ".join(planned.safety.violations)
            return out
        fault_at = rng.uniform(5, planned.safety.estimated_duration_sec * 0.9)
        drone = FaultyDrone(site.drone, NOW, battery, drain, fault=fault, fault_at=fault_at)
        service.approve_mission(operator, site.prop.id, planned.mission.id)
        service.run_mission(site.prop.id, planned.mission.id, drone, tick_sec=1.0)
        _judge(out, site, drone, planned.mission.id)
        return out
    finally:
        site.conn.close()


def _judge(out: Flight, site: Site, drone: FaultyDrone, mission_id: Any) -> None:
    repo = DroneRepository(site.conn)
    mission = repo.get_mission(site.prop.id, mission_id)
    stored = repo.get_drone(site.prop.id, site.drone.id)
    assert mission is not None and stored is not None
    out.status = mission.status.value
    docked = drone.phase == FlightPhase.DOCKED
    airborne = drone.phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING)
    fault = out.fault
    limit = SafetyValidator.STALE_TELEMETRY_SEC + 2 if fault in SILENT else 2.0
    # A patrol that finishes before the fault must be noticed is simply complete.
    finished = drone.finished_at is not None and drone.finished_at - drone.fault_at <= limit
    hit = drone.started and drone.phase_at_fault == FlightPhase.PATROLLING and not finished
    # With a dead radio nobody can confirm the docking, so people must be sent to check.
    unconfirmed = fault == "read_errors_permanent" and drone.started
    if docked:
        out.dock_battery = drone.battery_pct

    if airborne:
        out.problems["outcome"] = "supervision ended while the drone was airborne"
    elif fault in MUST_LAND and drone.started and docked:
        out.problems["outcome"] = "flew on although it had to land"
    elif fault not in MUST_LAND and not docked:
        out.problems["outcome"] = "did not return to its dock"
    elif fault not in HARMLESS and hit and mission.status != MissionStatus.INTERRUPTED:
        out.problems["outcome"] = f"mission stored as {mission.status.value}"
    elif fault in ("none", "read_errors_brief") and mission.status != MissionStatus.COMPLETED:
        out.problems["outcome"] = f"interrupted without need: {mission.interruption_reason}"

    inside = [site.prop.boundary.contains(lat, lon) for lat, lon in drone.positions]
    if fault != "blown_off_site" and not all(inside):
        out.problems["geofence"] = f"{inside.count(False)} s outside"

    if hit and fault not in HARMLESS | MUST_LAND:
        times = [t - drone.fault_at for t, c in drone.commands if c == "return_to_home"]
        if not times or not -1 <= times[0] <= limit:
            out.problems["reaction"] = f"after {times[0]:.1f} s" if times else "never"

    if fault != "battery_collapse" and drone.battery_pct <= 0:
        out.problems["battery"] = "battery empty"

    alerts = AlertRepository(site.conn).list_alerts(site.prop.id)
    mine = [a for a in alerts if a.mission_id == mission.id]
    if mission.status == MissionStatus.INTERRUPTED and not mine:
        out.problems["alert"] = "no alert"
    elif (not docked or unconfirmed) and not any(a.priority == AlertPriority.HIGH for a in mine):
        out.problems["alert"] = "no HIGH alert although the drone needs recovery"
    elif mission.status == MissionStatus.COMPLETED and mine:
        out.problems["alert"] = "alert for a completed patrol"

    expected = DroneStatus.CHARGING if docked and not unconfirmed else DroneStatus.ERROR
    if stored.status != expected:
        out.problems["record"] = f"drone stored as {stored.status.value}"
    elif mission.status == MissionStatus.INTERRUPTED and (
        not mission.interruption_reason or "None" in mission.interruption_reason
    ):
        out.problems["record"] = f"no usable reason: {mission.interruption_reason}"


def _approval_gate() -> Check:
    """A planned mission must not fly before a person approved it, whoever asks."""
    site = Site()
    try:
        service = PatrolMissionService(site.conn, limits=FlightLimits())
        drone = SimulatedDroneAdapter(site.drone, NOW)
        service.sync_telemetry(site.prop.id, drone)
        mission = service.plan_mission(
            site.actor(Role.OPERATOR), site.prop.id, site.drone.id, TriggerType.MANUAL,
            [site.vault.id],
        ).mission  # fmt: skip
        name = "an unapproved mission cannot fly"
        try:
            service.run_mission(site.prop.id, mission.id, drone)
        except MissionError:
            return Check(name, drone.phase == FlightPhase.DOCKED, "drone left its dock")
        return Check(name, False, "the mission ran")
    finally:
        site.conn.close()


@contextmanager
def _quiet_logs() -> Iterator[None]:
    """Injected faults log errors by design; hundreds of them would hide the report."""
    log = logging.getLogger("surveillance")
    before = log.level
    log.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        log.setLevel(before)
