"""End-to-end SIMULATED patrol: plan -> safety check -> human approval -> flight -> resume.

Run from the project root:
    python examples/simulated_patrol.py

Uses an in-memory database and the kinematic simulator. No real drone is involved.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from surveillance.core.security import Role, TokenPayload
from surveillance.db.repositories import DroneRepository, PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.drones import FlightLimits, PatrolMissionService, SimulatedDroneAdapter
from surveillance.schemas import Drone, GeoPolygon, MonitoringZone, Property, ZoneType


def box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    ring = [[lon0, lat0], [lon0 + size, lat0], [lon0 + size, lat0 + size], [lon0, lat0 + size]]
    return GeoPolygon(coordinates=[[*ring, ring[0]]])


def main() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    props, drones = PropertyRepository(conn), DroneRepository(conn)
    with db_transaction(conn):
        prop = props.create_property(Property(name="Demo Depot", boundary=box(77.0, 28.0, 0.004)))
        for name, ztype, lon, lat, size in [
            ("Server Vault", ZoneType.RESTRICTED, 77.0010, 28.0010, 0.0008),
            ("Main Gate", ZoneType.ENTRY_EXIT, 77.0030, 28.0005, 0.0005),
            ("Yard", ZoneType.GENERAL, 77.0025, 28.0025, 0.0008),
        ]:
            zone = MonitoringZone(
                property_id=prop.id, name=name, zone_type=ztype, polygon=box(lon, lat, size)
            )
            props.add_zone(zone)
        drone = drones.register_drone(
            Drone(property_id=prop.id, callsign="PATROL-1", home_lat=28.0002, home_lon=77.0002)
        )

    operator = TokenPayload(
        sub=str(uuid4()), username="ops.lead", role=Role.OPERATOR,
        property_ids=[str(prop.id)], exp=4_102_444_800,
    )  # fmt: skip
    service = PatrolMissionService(conn, limits=FlightLimits())
    # Wind picks up 60 s into the flight and drains the battery 8x faster.
    adapter = SimulatedDroneAdapter(
        drone,
        start_time=datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
        scheduled_faults={60.0: {"drain_multiplier": 8.0}},
    )

    service.sync_telemetry(prop.id, adapter)
    planned = service.plan_mission(operator, prop.id, drone.id)
    m = planned.mission
    print("== PLAN ==")
    print(f"mission {m.id}: {len(m.waypoints)} waypoints over {len(m.zone_ids)} zones")
    print(f"altitude {m.altitude_m} m, speed {m.speed_mps} m/s")
    print(f"estimated {m.plan_summary['estimated_duration_sec']} s "
          f"of {m.plan_summary['usable_flight_sec']} s usable")  # fmt: skip
    print(f"safety approved: {planned.safety.approved} {planned.safety.violations}")

    service.approve_mission(operator, prop.id, m.id)
    result = service.run_mission(prop.id, m.id, adapter)
    print("\n== FLIGHT (simulated) ==")
    print(f"status: {result.mission.status.value}, final phase: {result.final_phase.value}")
    flown = result.mission
    print(f"waypoints reached: {flown.completed_waypoints}/{len(flown.waypoints)}")
    for event in result.safety_events:
        print(f"safety event @ {event['time']}: {event['action']} -> {event['reasons']}")

    adapter.inject(drain_multiplier=1.0)  # wind drops
    adapter.wait(3600)  # recharge on the dock
    service.sync_telemetry(prop.id, adapter)
    recovery = service.resume_mission(operator, prop.id, m.id)
    service.approve_mission(operator, prop.id, recovery.mission.id)
    resumed = service.run_mission(prop.id, recovery.mission.id, adapter)
    print("\n== RECOVERY MISSION ==")
    remaining = len(recovery.mission.waypoints)
    print(f"{remaining} remaining waypoints -> {resumed.mission.status.value}")

    status = service.drone_status(prop.id, drone.id).to_dict()
    tel = status["latest_telemetry"]
    print(f"\ndrone {status['drone']['callsign']}: {status['drone']['status']}, "
          f"battery {tel['battery_pct']}%, {tel['docking_state']}")  # fmt: skip


if __name__ == "__main__":
    main()
