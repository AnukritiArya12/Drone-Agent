"""Phase 9: the mission supervisor keeps flights safe when telemetry, commands or storage fail."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from pydantic import ValidationError
from tests.unit.test_drones import LIMITS, T0, Site, _sample

from surveillance.alerts.service import AlertService
from surveillance.db.repositories import AlertRepository, DroneRepository
from surveillance.drones import FlightPhase, SafetyValidator, SimulatedDroneAdapter
from surveillance.schemas import (
    AlertPriority,
    DroneStatus,
    GeoPolygon,
    MissionStatus,
    PatrolMission,
    TelemetrySample,
    Waypoint,
)


class Flaky(SimulatedDroneAdapter):
    """Misbehaves from the 20th telemetry read on."""

    def __init__(self, *args: Any, mode: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.mode, self.reads, self.last = mode, 0, None

    def read_telemetry(self) -> TelemetrySample:
        self.reads += 1
        if self.reads >= 20:
            if self.mode == "frozen" and self.last:
                return self.last
            if self.mode == "dead" or (self.mode == "glitch" and self.reads < 24):
                raise ConnectionError("radio")
        self.last = super().read_telemetry()
        return self.last

    def return_to_home(self) -> None:
        if self.mode != "ignores_commands":
            super().return_to_home()


def _fly(mode: str = "ok", max_ticks: int | None = None, **kwargs: Any) -> tuple[Site, Any, Any]:
    site = Site()
    site.service.on_safety_event = AlertService(site.conn).raise_drone_safety_alert
    adapter = Flaky(site.drone, start_time=T0, mode=mode, **kwargs)
    mission = site.planned_and_approved(adapter)
    result = site.service.run_mission(site.prop.id, mission.id, adapter, max_ticks=max_ticks)
    return site, adapter, result


def _alerts(site: Site) -> list[AlertPriority]:
    return [a.priority for a in AlertRepository(site.conn).list_alerts(site.prop.id)]


def _drone_status(site: Site) -> DroneStatus:
    drone = DroneRepository(site.conn).get_drone(site.prop.id, site.drone.id)
    assert drone is not None
    return drone.status


def test_silent_telemetry_sends_the_drone_home() -> None:
    site, adapter, result = _fly("frozen")
    assert adapter.phase == FlightPhase.DOCKED
    assert result.mission.status == MissionStatus.INTERRUPTED
    assert "No new telemetry for 11s" in (result.mission.interruption_reason or "")
    assert _alerts(site) == [AlertPriority.MEDIUM]


def test_read_errors_do_not_end_supervision() -> None:
    site, _, result = _fly("glitch")
    assert result.mission.status == MissionStatus.COMPLETED and _alerts(site) == []

    site, adapter, result = _fly("dead")
    assert adapter.phase == FlightPhase.DOCKED  # it did go home, but nobody can confirm it
    assert result.mission.status == MissionStatus.INTERRUPTED
    assert _drone_status(site) == DroneStatus.ERROR
    assert sorted(_alerts(site)) == sorted([AlertPriority.HIGH, AlertPriority.MEDIUM])


def test_uncommanded_landing_raises_a_high_alert_with_a_reason() -> None:
    site, adapter, result = _fly(scheduled_faults={30: {"drain_multiplier": 5000.0}})
    assert adapter.phase == FlightPhase.LANDED_AWAY
    assert "landed by itself" in (result.mission.interruption_reason or "")
    assert _alerts(site) == [AlertPriority.HIGH]


def test_time_limit_is_supervised_until_docked_and_ignored_commands_are_reported() -> None:
    site, adapter, result = _fly(max_ticks=30)
    assert adapter.phase == FlightPhase.DOCKED
    assert "time limit" in (result.mission.interruption_reason or "")
    assert _drone_status(site) == DroneStatus.CHARGING

    site, adapter, result = _fly("ignores_commands", scheduled_faults={30: {"camera_ok": False}})
    # The patrol runs to its end, then the simulator flies home on its own.
    assert [e["action"] for e in result.safety_events].count("return_to_home") == 1


def test_storage_errors_do_not_end_supervision(monkeypatch: pytest.MonkeyPatch) -> None:
    real, count = DroneRepository.record_telemetry, 0

    def locked(self: DroneRepository, sample: TelemetrySample) -> None:
        nonlocal count
        count += 1
        if 30 < count < 40:
            raise sqlite3.OperationalError("database is locked")
        real(self, sample)

    monkeypatch.setattr(DroneRepository, "record_telemetry", locked)
    _, adapter, result = _fly()
    assert adapter.phase == FlightPhase.DOCKED
    assert result.mission.status == MissionStatus.COMPLETED


def test_legs_across_a_concave_boundary_are_refused() -> None:
    site = Site()
    # A "U": both arms are on site, the gap between them is not.
    ring = [
        [77.0, 28.0], [77.004, 28.0], [77.004, 28.004], [77.003, 28.004],
        [77.003, 28.001], [77.001, 28.001], [77.001, 28.004], [77.0, 28.004], [77.0, 28.0],
    ]  # fmt: skip
    prop = site.prop.model_copy(update={"boundary": GeoPolygon(coordinates=[ring])})
    telemetry = site.adapter().read_telemetry()

    def check(*points: tuple[float, float]) -> Any:
        mission = PatrolMission(
            property_id=prop.id,
            drone_id=site.drone.id,
            waypoints=[Waypoint(lat=lat, lon=lon) for lat, lon in points],
        )
        return SafetyValidator(LIMITS).validate_mission(mission, site.drone, prop, telemetry)

    across = check((28.003, 77.0005), (28.003, 77.0035))
    assert not across.approved and any("cross outside" in v for v in across.violations)
    around = check((28.003, 77.0005), (28.0005, 77.0005), (28.0005, 77.0035))
    assert around.approved, around.violations


def test_telemetry_rejects_impossible_positions() -> None:
    drone = Site().drone
    for bad in (float("nan"), 91.0):
        with pytest.raises(ValidationError):
            TelemetrySample.model_validate({**_sample(drone).model_dump(), "lat": bad})
