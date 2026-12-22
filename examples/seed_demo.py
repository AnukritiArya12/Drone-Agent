"""Seed the configured database with a demo site for the Phase 7 API and dashboard.

Creates users (random passwords, printed once), a property with zones, a simulated drone,
two weeks of normal daytime history, a night of synthetic observations that become
classified events and alerts, and a simulated patrol whose GPS fault raises a drone alert.

All observations are SYNTHETIC (generated here, not detected from real video) and the drone
is SIMULATED. Run once against an empty database:

    python examples/seed_demo.py
"""

from __future__ import annotations

import secrets
import sys
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import cv2
import numpy as np

from surveillance.analytics import AnomalyClassifier
from surveillance.config import get_settings
from surveillance.core.security import Role, TokenPayload
from surveillance.db.repositories import (
    DroneRepository,
    EventRepository,
    PropertyRepository,
    UserRepository,
)
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.drones import SimulatedDroneAdapter
from surveillance.processing import ActivityProcessor
from surveillance.schemas import (
    ActivityEvent,
    ActivityType,
    Drone,
    GeoPolygon,
    MediaAsset,
    MediaType,
    MonitoringZone,
    Property,
    ZoneType,
)
from surveillance.storage.media_store import LocalMediaStore
from surveillance.workers import build_alert_service, build_mission_service

TZ = "Asia/Kolkata"


def box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    ring = [[lon0, lat0], [lon0 + size, lat0], [lon0 + size, lat0 + size], [lon0, lat0 + size]]
    return GeoPolygon(coordinates=[[*ring, ring[0]]])


def synthetic_keyframe(label: str, when: datetime) -> bytes:
    """A clearly-labelled synthetic image (not camera footage)."""
    img = np.full((240, 320, 3), 40, dtype=np.uint8)
    cv2.rectangle(img, (140, 80), (180, 200), (90, 200, 90), 2)
    cv2.circle(img, (160, 65), 14, (90, 200, 90), 2)
    cv2.putText(img, "SYNTHETIC", (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
    cv2.putText(img, label, (8, 225), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (230, 230, 230), 1)
    cv2.putText(
        img, f"{when:%Y-%m-%d %H:%M}Z", (8, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (230, 230, 230), 1
    )
    return cv2.imencode(".jpg", img)[1].tobytes()


def main() -> None:
    settings = get_settings()
    conn = init_db(get_connection(settings.database_url))
    if conn.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone():
        sys.exit("Refusing to seed: this database already has an admin user.")

    media_store = LocalMediaStore(settings.media_storage_root)
    events_repo = EventRepository(conn)
    now = datetime.now(UTC).replace(second=0, microsecond=0)

    with db_transaction(conn):
        props = PropertyRepository(conn)
        prop = props.create_property(
            Property(
                name="Riverside Logistics Depot (demo)",
                timezone=TZ,
                boundary=box(77.0, 28.0, 0.004),
            )
        )
        zones = {
            "Warehouse Vault": props.add_zone(
                MonitoringZone(
                    property_id=prop.id,
                    name="Warehouse Vault",
                    zone_type=ZoneType.RESTRICTED,
                    polygon=box(77.0010, 28.0010, 0.0008),
                    rules_config={"quiet_hours": [22, 6], "forbidden_classes": ["person"]},
                )
            ),
            "Main Gate": props.add_zone(
                MonitoringZone(
                    property_id=prop.id,
                    name="Main Gate",
                    zone_type=ZoneType.ENTRY_EXIT,
                    polygon=box(77.0002, 28.0002, 0.0006),
                    rules_config={"quiet_hours": [23, 5]},
                )
            ),
            "Truck Parking": props.add_zone(
                MonitoringZone(
                    property_id=prop.id,
                    name="Truck Parking",
                    zone_type=ZoneType.PARKING,
                    polygon=box(77.0024, 28.0024, 0.0010),
                )
            ),
        }
        drone = DroneRepository(conn).register_drone(
            Drone(property_id=prop.id, callsign="HAWK-1", home_lat=28.0003, home_lon=77.0003)
        )
        users = UserRepository(conn)
        passwords = {
            name: secrets.token_urlsafe(12) for name in ("admin", "operator", "reviewer", "viewer")
        }
        users.create_user("admin", passwords["admin"], Role.ADMIN, [])
        operator = users.create_user("operator", passwords["operator"], Role.OPERATOR, [prop.id])
        users.create_user("reviewer", passwords["reviewer"], Role.REVIEWER, [prop.id])
        users.create_user("viewer", passwords["viewer"], Role.VIEWER, [prop.id])

        # Two weeks of normal daytime traffic: the baseline later observations are compared to.
        # These are classified (as the pipeline would have done) but raise no alerts.
        classifier = AnomalyClassifier(conn)
        rng = np.random.default_rng(7)
        for day in range(14, 0, -1):
            for _ in range(6):
                start = (now - timedelta(days=day)).replace(
                    hour=int(rng.integers(5, 11)), minute=int(rng.integers(0, 59))
                )
                zone = zones["Main Gate"] if rng.random() < 0.5 else zones["Truck Parking"]
                past = events_repo.add_activity_event(
                    ActivityEvent(
                        property_id=prop.id,
                        zone_id=zone.id,
                        track_id=f"hist-{uuid4().hex[:6]}",
                        object_class=str(rng.choice(["person", "car", "truck"])),
                        activity_type=ActivityType.TRANSIT,
                        start_time=start,
                        end_time=start + timedelta(seconds=40),
                        duration_sec=40,
                        confidence=0.85,
                    )
                )
                classifier.classify_event(past)

    def observe(
        zone: str, minutes_ago: int, activity: ActivityType, duration: float, obj: str = "person"
    ) -> ActivityEvent:
        start = now - timedelta(minutes=minutes_ago)
        uri = media_store.save_bytes(
            prop.id,
            None,
            f"{uuid4().hex}.jpg",
            synthetic_keyframe(f"{obj} {activity.value} @ {zone}", start),
            start,
        )
        asset = events_repo.add_media_asset(
            MediaAsset(
                property_id=prop.id,
                zone_id=zones[zone].id,
                media_type=MediaType.KEYFRAME,
                storage_uri=uri,
                start_time=start,
            )
        )
        return events_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=zones[zone].id,
                track_id=f"trk-{uuid4().hex[:6]}",
                object_class=obj,
                activity_type=activity,
                start_time=start,
                end_time=start + timedelta(seconds=duration),
                duration_sec=duration,
                confidence=0.88,
                evidence_media_ids=[asset.id],
            )
        )

    with db_transaction(conn):
        fresh = [
            observe("Truck Parking", 95, ActivityType.TRANSIT, 30, "truck"),
            observe("Main Gate", 70, ActivityType.LOITERING, 240),
            observe("Warehouse Vault", 40, ActivityType.TRANSIT, 25),
            observe("Warehouse Vault", 32, ActivityType.TRANSIT, 20),  # same situation: suppressed
            observe("Warehouse Vault", 25, ActivityType.LOITERING, 420),  # escalates severity
        ]
    alert_service = build_alert_service(conn, settings)
    results = ActivityProcessor(conn, alert_service=alert_service).process_events(fresh)

    # A simulated patrol where the GPS fix drops mid-flight: the deterministic safety rules
    # return the drone home and raise a drone-safety alert.
    actor = TokenPayload(
        sub=str(operator.id),
        username="operator",
        role=Role.OPERATOR,
        property_ids=[str(prop.id)],
        exp=4_102_444_800,
    )
    missions = build_mission_service(conn, settings)
    adapter = SimulatedDroneAdapter(
        drone, start_time=now - timedelta(minutes=15), scheduled_faults={60.0: {"gps_fix": False}}
    )
    missions.sync_telemetry(prop.id, adapter)
    planned = missions.plan_mission(actor, prop.id, drone.id)
    missions.approve_mission(actor, prop.id, planned.mission.id)
    run = missions.run_mission(prop.id, planned.mission.id, adapter)
    conn.close()

    print("Seeded demo site:", prop.name)
    for r in results:
        print(
            f"  {r.event.object_class:6} {r.event.activity_type.value:9} -> "
            f"{r.classification.classification.value:10} -> {r.alert.action.value}"
        )
    print(
        f"  simulated mission: {run.mission.status.value} "
        f"({run.mission.interruption_reason or 'no interruption'})"
    )
    print("\nDemo accounts (passwords shown once; store them now):")
    for name, pw in passwords.items():
        print(f"  {name:9} {pw}")
    print("\nStart the API:       uvicorn surveillance.api.app:create_app --factory --port 8000")
    print("Start the dashboard: streamlit run src/surveillance/dashboard/app.py")
    print("Reports and the assistant are under 'Reports' and 'Assistant' in the dashboard;")
    print("the assistant needs GOOGLE_API_KEY in .env.")


if __name__ == "__main__":
    main()
