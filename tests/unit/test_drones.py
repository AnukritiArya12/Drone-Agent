"""Phase 6: patrol planning, deterministic flight safety, simulator, and mission lifecycle."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from surveillance.core.geometry import haversine_m
from surveillance.core.security import AuthError, Role, TokenPayload
from surveillance.db.repositories import AuditRepository, DroneRepository, PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.drones import (
    FlightAction,
    FlightLimits,
    FlightPhase,
    MissionError,
    PatrolMissionService,
    PatrolPlanner,
    SafetyValidator,
    SimulatedDroneAdapter,
)
from surveillance.schemas import (
    Drone,
    DroneCapabilities,
    DroneStatus,
    GeoPolygon,
    MissionStatus,
    MonitoringZone,
    PatrolMission,
    PatrolScheduleConfig,
    Property,
    TelemetrySample,
    TriggerType,
    Waypoint,
    ZoneType,
)

T0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
LIMITS = FlightLimits(
    regulatory_max_altitude_m=120.0, min_flight_altitude_m=10.0, landing_reserve_sec=60.0
)


def _box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    return GeoPolygon(
        coordinates=[
            [
                [lon0, lat0],
                [lon0 + size, lat0],
                [lon0 + size, lat0 + size],
                [lon0, lat0 + size],
                [lon0, lat0],
            ]
        ]
    )


class Site:
    """A ~440 m property with three zones and one docked drone."""

    def __init__(
        self, schedule: PatrolScheduleConfig | None = None, caps: DroneCapabilities | None = None
    ) -> None:
        self.conn = init_db(get_connection("sqlite:///:memory:"))
        props = PropertyRepository(self.conn)
        with db_transaction(self.conn):
            self.prop = props.create_property(
                Property(
                    name="Depot",
                    boundary=_box(77.0, 28.0, 0.004),
                    schedule=schedule or PatrolScheduleConfig(),
                )
            )
            self.general = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Yard",
                    zone_type=ZoneType.GENERAL,
                    polygon=_box(77.0025, 28.0025, 0.0008),
                )
            )
            self.restricted = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Vault",
                    zone_type=ZoneType.RESTRICTED,
                    polygon=_box(77.0010, 28.0010, 0.0008),
                )
            )
            self.gate = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Gate",
                    zone_type=ZoneType.ENTRY_EXIT,
                    polygon=_box(77.0030, 28.0005, 0.0005),
                    rules_config={"coverage": "perimeter"},
                )
            )
            self.drone = DroneRepository(self.conn).register_drone(
                Drone(
                    property_id=self.prop.id,
                    callsign="P-1",
                    home_lat=28.0002,
                    home_lon=77.0002,
                    capabilities=caps or DroneCapabilities(),
                )
            )
        self.zones = props.list_zones(self.prop.id)
        self.operator = _actor(Role.OPERATOR, self.prop.id)
        self.service = PatrolMissionService(self.conn, limits=LIMITS)

    def adapter(self, **kwargs: object) -> SimulatedDroneAdapter:
        return SimulatedDroneAdapter(self.drone, start_time=T0, **kwargs)  # type: ignore[arg-type]

    def planned_and_approved(
        self, adapter: SimulatedDroneAdapter, **plan_kwargs: object
    ) -> PatrolMission:
        self.service.sync_telemetry(self.prop.id, adapter)
        planned = self.service.plan_mission(
            self.operator, self.prop.id, self.drone.id, **plan_kwargs
        )  # type: ignore[arg-type]
        assert planned.safety.approved, planned.safety.violations
        return self.service.approve_mission(self.operator, self.prop.id, planned.mission.id)


def _actor(role: Role, *property_ids: object) -> TokenPayload:
    return TokenPayload(
        sub=str(uuid4()),
        username=f"{role.value}-1",
        role=role,
        property_ids=[str(p) for p in property_ids],
        exp=4_102_444_800,
    )


# ---------------------------------------------------------------------- planner


def test_planner_covers_zones_inside_geofence_in_priority_order() -> None:
    site = Site()
    plan = PatrolPlanner(LIMITS).plan(site.prop, site.zones, site.drone, TriggerType.SCHEDULED)

    assert set(plan.zone_ids) == {site.restricted.id, site.gate.id, site.general.id}
    assert not plan.deferred_zone_ids
    # Restricted (tier 1) first, then entry/exit (tier 3), then general (tier 5).
    zone_order = list(dict.fromkeys(w.zone_id for w in plan.waypoints))
    assert zone_order == [site.restricted.id, site.gate.id, site.general.id]
    assert all(site.prop.boundary.contains(w.lat, w.lon) for w in plan.waypoints)
    assert plan.estimated_duration_sec <= plan.usable_flight_sec

    # Area sweep lines are no further apart than the camera-footprint spacing.
    spacing = PatrolPlanner(LIMITS).sweep_spacing_m(plan.altitude_m, 70.0)
    vault = [w for w in plan.waypoints if w.zone_id == site.restricted.id]
    row_lats = sorted({round(w.lat, 7) for w in vault})
    gaps = [haversine_m(a, 77.0, b, 77.0) for a, b in zip(row_lats, row_lats[1:], strict=False)]
    assert gaps and max(gaps) <= spacing + 0.5
    # Each zone's first waypoint carries the configured hover.
    assert vault[0].hover_sec > 0


def test_planner_removes_duplicate_coverage_of_overlapping_zones() -> None:
    site = Site()
    duplicate = site.restricted.model_copy(update={"id": uuid4(), "name": "Vault (copy)"})
    planner = PatrolPlanner(LIMITS)
    single = planner.plan(site.prop, [site.restricted], site.drone, TriggerType.SCHEDULED)
    double = planner.plan(
        site.prop, [site.restricted, duplicate], site.drone, TriggerType.SCHEDULED
    )

    assert len(double.waypoints) == len(single.waypoints)
    assert duplicate.id in double.zone_ids
    assert any("already covered" in n for n in double.notes)


def test_planner_defers_zones_that_exceed_battery_budget() -> None:
    site = Site()
    plan = PatrolPlanner(LIMITS).plan(
        site.prop, site.zones, site.drone, TriggerType.SCHEDULED, battery_pct=30.0
    )
    # 30% of 1800 s minus (20% RTH reserve + 60 s landing reserve) = 120 s usable.
    assert math.isclose(plan.usable_flight_sec, 120.0)
    assert plan.deferred_zone_ids
    assert plan.requires_additional_sortie
    assert plan.estimated_duration_sec <= plan.usable_flight_sec


def test_planner_trigger_rules_geofence_and_limits() -> None:
    site = Site(
        schedule=PatrolScheduleConfig(altitude_m=100.0, speed_mps=20.0),
        caps=DroneCapabilities(max_altitude_m=60.0, max_speed_mps=12.0),
    )
    planner = PatrolPlanner(LIMITS)

    event = planner.plan(
        site.prop, site.zones, site.drone, TriggerType.EVENT, target_zone_ids=[site.general.id]
    )
    assert list(dict.fromkeys(w.zone_id for w in event.waypoints)) == [
        site.general.id,
        site.gate.id,
    ]
    assert event.altitude_m == 60.0 and event.speed_mps == 12.0
    assert any("clamped" in n for n in event.notes)

    with pytest.raises(ValueError, match="requires target zone ids"):
        planner.plan(site.prop, site.zones, site.drone, TriggerType.MANUAL)
    with pytest.raises(ValueError, match="Unknown zone"):
        planner.plan(
            site.prop, site.zones, site.drone, TriggerType.MANUAL, target_zone_ids=[uuid4()]
        )

    outside = MonitoringZone(
        property_id=site.prop.id, name="Neighbour", polygon=_box(77.01, 28.01, 0.0005)
    )
    plan = planner.plan(site.prop, [outside], site.drone, TriggerType.SCHEDULED)
    assert plan.waypoints == [] and plan.excluded_zone_ids == [outside.id]


# ---------------------------------------------------------------------- safety rules


def _sample(drone: Drone, **overrides: object) -> TelemetrySample:
    base: dict[str, object] = dict(
        time=T0,
        drone_id=drone.id,
        lat=28.001,
        lon=77.001,
        altitude_m=25.0,
        speed_mps=5.0,
        heading_deg=90.0,
        battery_pct=80.0,
        est_remaining_sec=1440,
    )
    base.update(overrides)
    return TelemetrySample(**base)  # type: ignore[arg-type]


def test_preflight_validation_reports_every_violation() -> None:
    site = Site()
    validator = SafetyValidator(LIMITS)
    mission = PatrolMission(
        property_id=site.prop.id,
        drone_id=site.drone.id,
        waypoints=[Waypoint(lat=28.001, lon=77.001), Waypoint(lat=28.05, lon=77.05)],
        altitude_m=150.0,
    )
    no_tel = validator.validate_mission(mission, site.drone, site.prop, None)
    assert not no_tel.approved
    text = " ".join(no_tel.violations)
    assert "Altitude 150.0m" in text and "outside the property geofence" in text
    assert "No telemetry" in text

    faulty = validator.validate_mission(
        mission, site.drone, site.prop, _sample(site.drone, gps_fix=False, warnings=["MOTOR_TEMP"])
    )
    assert any("GPS" in v for v in faulty.violations)
    assert any("MOTOR_TEMP" in v for v in faulty.violations)


def test_in_flight_rules_and_endurance_estimates() -> None:
    site = Site()
    validator = SafetyValidator(LIMITS)
    remaining = [Waypoint(lat=28.003, lon=77.003)]

    ok = validator.assess(_sample(site.drone), site.drone, remaining, 5.0, site.prop.boundary)
    assert ok.action == FlightAction.CONTINUE
    assert ok.battery_sufficient and not ok.needs_additional_drone
    # usable = 1440 - (360 + 60) = 1020 s; continue_for = usable - time to fly home.
    assert math.isclose(ok.usable_remaining_sec, 1020.0)
    assert math.isclose(ok.continue_for_sec, 1020.0 - ok.return_to_home_sec)
    assert ok.rth_due_at == T0 + timedelta(seconds=ok.continue_for_sec)

    gps = validator.assess(
        _sample(site.drone, gps_fix=False, connectivity_ok=False), site.drone, remaining, 5.0
    )
    assert gps.action == FlightAction.LAND_IMMEDIATELY  # GPS loss outranks link loss

    link = validator.assess(_sample(site.drone, connectivity_ok=False), site.drone, remaining, 5.0)
    assert link.action == FlightAction.RETURN_TO_HOME

    low = validator.assess(
        _sample(site.drone, battery_pct=19.0, est_remaining_sec=342), site.drone, remaining, 5.0
    )
    assert low.action == FlightAction.RETURN_TO_HOME
    assert low.needs_additional_drone and low.deficit_sec > 0

    stale = validator.assess(
        _sample(site.drone), site.drone, remaining, 5.0, now=T0 + timedelta(seconds=30)
    )
    assert any("TELEMETRY_STALE" in w for w in stale.warnings)


# ---------------------------------------------------------------------- mission lifecycle


def test_full_mission_lifecycle_requires_human_approval() -> None:
    site = Site()
    adapter = site.adapter()
    site.service.sync_telemetry(site.prop.id, adapter)
    planned = site.service.plan_mission(site.operator, site.prop.id, site.drone.id)
    assert planned.mission.status == MissionStatus.PLANNED and planned.safety.approved

    # Cannot fly before a human approves; viewers cannot approve.
    with pytest.raises(MissionError, match="approved before flight"):
        site.service.run_mission(site.prop.id, planned.mission.id, adapter)
    with pytest.raises(AuthError):
        site.service.approve_mission(
            _actor(Role.VIEWER, site.prop.id), site.prop.id, planned.mission.id
        )

    approved = site.service.approve_mission(site.operator, site.prop.id, planned.mission.id)
    assert approved.approved_by == "operator-1"

    result = site.service.run_mission(site.prop.id, planned.mission.id, adapter)
    assert result.simulated is True
    assert result.final_phase == FlightPhase.DOCKED
    assert result.mission.status == MissionStatus.COMPLETED
    assert result.mission.completed_waypoints == len(result.mission.waypoints)
    assert not result.safety_events

    drones = DroneRepository(site.conn)
    assert drones.get_drone(site.prop.id, site.drone.id).status == DroneStatus.CHARGING  # type: ignore[union-attr]
    telemetry = drones.list_mission_telemetry(planned.mission.id)
    assert len(telemetry) == result.telemetry_samples - 1  # final docked sample has no mission id
    assert all(
        (b.time - a.time) == timedelta(seconds=1)
        for a, b in zip(telemetry, telemetry[1:], strict=False)
    )

    actions = [r.action for r in AuditRepository(site.conn).list_for_property(site.prop.id)]
    assert {"mission.plan", "mission.approve", "mission.start", "mission.completed"} <= set(actions)

    # A scheduled patrol right after skips zones that were just covered.
    later = site.service.plan_mission(site.operator, site.prop.id, site.drone.id, now=adapter.clock)
    assert later.mission.waypoints == [] and not later.safety.approved


def test_low_battery_triggers_rth_and_mission_can_be_resumed() -> None:
    site = Site()
    adapter = site.adapter(drain_multiplier=3.0)  # strong headwind: battery drains 3x faster
    site.service.sync_telemetry(site.prop.id, adapter)
    planned = site.service.plan_mission(site.operator, site.prop.id, site.drone.id)
    # Planning uses the flight controller's endurance estimate (which reflects the wind), so
    # only the highest-priority zones fit and the rest are deferred to another sortie.
    assert planned.safety.approved
    assert planned.plan is not None and planned.plan.requires_additional_sortie
    assert planned.mission.zone_ids[0] == site.restricted.id

    # Plan with normal drain, then the wind picks up mid-flight.
    site2 = Site()
    adapter2 = site2.adapter(scheduled_faults={30.0: {"drain_multiplier": 8.0}})
    mission = site2.planned_and_approved(adapter2)
    result = site2.service.run_mission(site2.prop.id, mission.id, adapter2)

    assert result.mission.status == MissionStatus.INTERRUPTED
    assert result.final_phase == FlightPhase.DOCKED
    assert 0 < result.mission.completed_waypoints < len(result.mission.waypoints)
    assert result.safety_events[0]["action"] == "return_to_home"
    assert result.mission.interruption_reason

    # Recharge on the dock, then resume only the unvisited waypoints.
    adapter2.inject(drain_multiplier=1.0)
    adapter2.wait(3600)
    site2.service.sync_telemetry(site2.prop.id, adapter2)
    recovery = site2.service.resume_mission(site2.operator, site2.prop.id, mission.id)
    assert recovery.mission.parent_mission_id == mission.id
    assert recovery.mission.waypoints == result.mission.remaining_waypoints
    assert recovery.safety.approved and recovery.mission.status == MissionStatus.PLANNED

    site2.service.approve_mission(site2.operator, site2.prop.id, recovery.mission.id)
    finished = site2.service.run_mission(site2.prop.id, recovery.mission.id, adapter2)
    assert finished.mission.status == MissionStatus.COMPLETED


def test_link_loss_returns_home_and_gps_loss_lands_in_place() -> None:
    site = Site()
    adapter = site.adapter(scheduled_faults={20.0: {"connectivity_ok": False}})
    mission = site.planned_and_approved(adapter)
    result = site.service.run_mission(site.prop.id, mission.id, adapter)
    assert result.mission.status == MissionStatus.INTERRUPTED
    assert result.final_phase == FlightPhase.DOCKED
    assert "connectivity" in (result.mission.interruption_reason or "").lower()

    site2 = Site()
    adapter2 = site2.adapter(scheduled_faults={20.0: {"gps_fix": False}})
    mission2 = site2.planned_and_approved(adapter2)
    result2 = site2.service.run_mission(site2.prop.id, mission2.id, adapter2)
    assert result2.final_phase == FlightPhase.LANDED_AWAY
    assert result2.mission.status == MissionStatus.INTERRUPTED
    assert "Emergency landing" in (result2.mission.interruption_reason or "")
    drone = DroneRepository(site2.conn).get_drone(site2.prop.id, site2.drone.id)
    assert drone is not None and drone.status == DroneStatus.ERROR


def test_drone_status_report_recommends_standby_drone() -> None:
    site = Site()
    drones = DroneRepository(site.conn)
    with db_transaction(site.conn):
        standby = drones.register_drone(
            Drone(property_id=site.prop.id, callsign="P-2", home_lat=28.0003, home_lon=77.0003)
        )
        drones.record_telemetry(
            _sample(standby, battery_pct=100.0, est_remaining_sec=1800, docking_state="docked")
        )
    adapter = site.adapter(scheduled_faults={40.0: {"drain_multiplier": 8.0}})
    mission = site.planned_and_approved(adapter)

    # Fly part of the mission by hand so the report sees an ACTIVE mission mid-flight.
    adapter.upload_mission(mission)
    adapter.start_mission()
    mission.status = MissionStatus.ACTIVE
    with db_transaction(site.conn):
        drones.save_mission_state(mission)
    for _ in range(45):
        adapter.wait(1.0)
    with db_transaction(site.conn):
        drones.record_telemetry(adapter.read_telemetry())

    report = site.service.drone_status(site.prop.id, site.drone.id, now=adapter.clock).to_dict()
    assert report["active_mission_id"] == str(mission.id)
    assert report["assessment"]["needs_additional_drone"] is True
    assert report["standby_drone_ids"] == [str(standby.id)]
