"""Unit tests for plain SQLite SQL repositories and tenant-scoped queries."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from surveillance.core.audit import AuditRecord
from surveillance.core.security import Role
from surveillance.db.repositories import (
    AlertRepository,
    AuditRepository,
    DroneRepository,
    EventRepository,
    PropertyRepository,
    UserRepository,
)
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.schemas import (
    ActivityClassification,
    ActivityEvent,
    ActivityType,
    Alert,
    AlertPriority,
    AlertStatus,
    ClassificationLabel,
    Drone,
    GeoPolygon,
    MissionStatus,
    MonitoringZone,
    PatrolMission,
    Property,
    TelemetrySample,
    ZoneType,
)


def _sample_poly() -> GeoPolygon:
    return GeoPolygon(
        coordinates=[[[77.0, 28.0], [77.01, 28.0], [77.01, 28.01], [77.0, 28.01], [77.0, 28.0]]]
    )


def test_end_to_end_sql_repositories() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))

    with db_transaction(conn):
        prop_repo = PropertyRepository(conn)
        drone_repo = DroneRepository(conn)
        event_repo = EventRepository(conn)
        alert_repo = AlertRepository(conn)
        audit_repo = AuditRepository(conn)
        user_repo = UserRepository(conn)

        # 1. Property & Zone
        prop = prop_repo.create_property(Property(name="North Depot", boundary=_sample_poly()))
        zone = prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Gate A",
                zone_type=ZoneType.ENTRY_EXIT,
                polygon=_sample_poly(),
            )
        )
        assert len(prop_repo.list_zones(prop.id)) == 1

        # 2. Drone, Mission & Telemetry
        drone = drone_repo.register_drone(
            Drone(property_id=prop.id, callsign="PATROL-1", home_lat=28.005, home_lon=77.005)
        )
        mission = drone_repo.create_mission(
            PatrolMission(property_id=prop.id, drone_id=drone.id, zone_ids=[zone.id])
        )
        drone_repo.update_mission_status(mission.id, MissionStatus.ACTIVE)
        drone_repo.record_telemetry(
            TelemetrySample(
                drone_id=drone.id,
                mission_id=mission.id,
                lat=28.005,
                lon=77.005,
                altitude_m=25.0,
                speed_mps=4.5,
                heading_deg=90.0,
                battery_pct=88.0,
                est_remaining_sec=1400,
            )
        )
        latest = drone_repo.get_latest_telemetry(drone.id)
        assert latest is not None
        assert latest.battery_pct == 88.0

        # 3. Activity Event & Classification
        now = datetime.now(UTC)
        event = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=zone.id,
                mission_id=mission.id,
                track_id="trk-001",
                object_class="car",
                activity_type=ActivityType.STATIONARY,
                start_time=now - timedelta(minutes=5),
                end_time=now,
                duration_sec=300.0,
                confidence=0.91,
            )
        )
        cls = event_repo.add_classification(
            ActivityClassification(
                activity_event_id=event.id,
                classification=ClassificationLabel.UNUSUAL,
                confidence=0.82,
                explanation="Vehicle stationary at Gate A for 5 minutes outside typical hours.",
                supporting_factors={"dwell_sec": 300.0},
            )
        )
        fetched_cls = event_repo.get_classification_for_event(event.id)
        assert fetched_cls is not None
        assert fetched_cls.classification == ClassificationLabel.UNUSUAL

        # 4. Alert & Dedup
        alert = alert_repo.create_alert(
            Alert(
                property_id=prop.id,
                zone_id=zone.id,
                classification_id=cls.id,
                dedup_key=f"{zone.id}:trk-001:stationary",
                classification=ClassificationLabel.UNUSUAL,
                priority=AlertPriority.MEDIUM,
                confidence=0.82,
                title="Stationary vehicle at Gate A",
                description="Car stationary for 5 minutes.",
                reason="Exceeds baseline dwell time.",
                recommended_action="Review keyframe and confirm if authorized delivery.",
            )
        )
        assert alert_repo.find_active_by_dedup_key(prop.id, alert.dedup_key) is not None
        updated = alert_repo.update_status(prop.id, alert.id, AlertStatus.ACKNOWLEDGED, "op1")
        assert updated is not None
        assert updated.acknowledged_by == "op1"

        # 5. User & Audit
        user = user_repo.create_user("op1", "SecretPass123!", Role.OPERATOR, [prop.id])
        assert user.username == "op1"
        audit_repo.log(
            AuditRecord(
                actor_id=str(uuid4()),
                action="alert.acknowledge",
                resource_type="alert",
                resource_id=str(alert.id),
                property_id=str(prop.id),
            )
        )
        assert len(audit_repo.list_for_property(prop.id)) == 1
