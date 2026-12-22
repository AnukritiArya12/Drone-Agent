"""Shared evaluation and test data: a property in Asia/Kolkata with hand-counted records.

The clock is fixed at Friday 2026-12-18 12:00 local, so every expected number in the
reporting and assistant tests and evaluations can be checked by reading this file.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from surveillance.agents.tools import SurveillanceToolkit
from surveillance.core.security import Role, TokenPayload
from surveillance.db.repositories import (
    AlertRepository,
    DroneRepository,
    EventRepository,
    PropertyRepository,
)
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.schemas import (
    ActivityClassification,
    ActivityEvent,
    ActivityType,
    Alert,
    AlertEvent,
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
    Waypoint,
    ZoneType,
)

TZ = "Asia/Kolkata"
IST = timedelta(hours=5, minutes=30)
NOW = (datetime(2026, 12, 18, 12, 0) - IST).replace(tzinfo=UTC)  # Friday 12:00 local
L = ClassificationLabel


def local(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    """A December 2026 local (IST) wall-clock time as an aware UTC datetime."""
    return (datetime(2026, 12, day, hour, minute, second) - IST).replace(tzinfo=UTC)


def _box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    ring = [[lon0, lat0], [lon0 + size, lat0], [lon0 + size, lat0 + size], [lon0, lat0 + size]]
    return GeoPolygon(coordinates=[[*ring, ring[0]]])


class Site:
    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self.conn = conn or init_db(get_connection("sqlite:///:memory:"))
        props = PropertyRepository(self.conn)
        self.events = EventRepository(self.conn)
        with db_transaction(self.conn):
            self.prop = props.create_property(
                Property(name="Depot", timezone=TZ, boundary=_box(77.0, 28.0, 0.004))
            )
            self.other = props.create_property(Property(name="Other", boundary=_box(70, 20, 0.01)))
            self.vault = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Vault",
                    zone_type=ZoneType.RESTRICTED,
                    polygon=_box(77.001, 28.001, 0.0008),
                )
            )
            self.gate = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Gate",
                    zone_type=ZoneType.ENTRY_EXIT,
                    polygon=_box(77.002, 28.002, 0.0008),
                )
            )
            # Today (Friday 18th, local)
            self.e1 = self.add(
                self.vault, "person", ActivityType.LOITERING, local(18, 9), 300, L.DANGEROUS
            )
            self.e2 = self.add(
                self.vault,
                "person",
                ActivityType.TRANSIT,
                local(18, 10),
                20,
                L.SUSPICIOUS,
                override=L.NORMAL,
            )
            self.e3 = self.add(self.gate, "car", ActivityType.TRANSIT, local(18, 11), 30, L.NORMAL)
            self.e4 = self.add(
                self.gate, "car", ActivityType.STATIONARY, local(18, 0), 5, L.UNUSUAL
            )
            self.e5 = self.add(
                self.gate, "person", ActivityType.TRANSIT, local(18, 11, 30), 15, None
            )
            # Yesterday (17th); y2 is one second before local midnight
            self.add(self.gate, "car", ActivityType.TRANSIT, local(17, 10), 30, L.NORMAL)
            self.add(self.gate, "car", ActivityType.TRANSIT, local(17, 23, 59, 59), 10, L.NORMAL)
            self.add(self.vault, "person", ActivityType.TRANSIT, local(17, 22), 40, L.SUSPICIOUS)
            # 60 ordinary trucks on the 16th: more than one tool page (50)
            for i in range(60):
                self.add(
                    self.gate,
                    "truck",
                    ActivityType.TRANSIT,
                    local(16, 8) + timedelta(minutes=i),
                    10,
                    L.NORMAL,
                )

            alerts = AlertRepository(self.conn)
            self.a1 = self.alert(alerts, AlertPriority.HIGH, AlertStatus.OPEN, local(18, 9, 1))
            self.a2 = self.alert(
                alerts, AlertPriority.MEDIUM, AlertStatus.RESOLVED, local(18, 10, 1)
            )
            self.alert(alerts, AlertPriority.LOW, AlertStatus.OPEN, local(17, 22, 1))
            alerts.add_event(
                AlertEvent(
                    alert_id=self.a1.id,
                    property_id=self.prop.id,
                    action="created",
                    actor="system:alerts",
                    time=local(18, 9, 1),
                )
            )
            alerts.add_event(
                AlertEvent(
                    alert_id=self.a1.id,
                    property_id=self.prop.id,
                    action="escalated",
                    actor="system:alerts",
                    time=local(18, 9, 6),
                )
            )

            self.drone, self.mission = self.flight()

    def add(self, zone, obj, kind, start, dur, label, override=None) -> ActivityEvent:  # type: ignore[no-untyped-def]
        event = self.events.add_activity_event(
            ActivityEvent(
                property_id=self.prop.id,
                zone_id=zone.id,
                track_id=f"trk-{uuid4().hex[:4]}",
                object_class=obj,
                activity_type=kind,
                start_time=start,
                end_time=start + timedelta(seconds=dur),
                duration_sec=dur,
                confidence=0.9,
                evidence_media_ids=[uuid4()],
            )
        )
        if label is not None:
            self.events.add_classification(
                ActivityClassification(
                    activity_event_id=event.id,
                    classification=label,
                    confidence=0.9,
                    explanation=f"test {label}",
                    human_verified=override is not None,
                    human_override_label=override,
                    verified_by="rev" if override else None,
                )
            )
        return event

    def alert(self, repo, priority, status, created) -> Alert:  # type: ignore[no-untyped-def]
        return repo.create_alert(
            Alert(
                property_id=self.prop.id,
                zone_id=self.vault.id,
                dedup_key=f"k-{uuid4()}",
                priority=priority,
                status=status,
                confidence=0.9,
                title=f"{priority} alert",
                description="d",
                reason=f"{priority} reason",
                recommended_action="look",
                created_at=created,
                last_seen_at=created,
            )
        )

    def flight(self) -> tuple[Drone, PatrolMission]:
        repo = DroneRepository(self.conn)
        drone = repo.register_drone(
            Drone(property_id=self.prop.id, callsign="P-1", home_lat=28.0002, home_lon=77.0002)
        )
        mission = repo.create_mission(
            PatrolMission(
                property_id=self.prop.id,
                drone_id=drone.id,
                zone_ids=[self.vault.id],
                waypoints=[Waypoint(lat=28.001 + i * 0.0002, lon=77.001) for i in range(4)],
                status=MissionStatus.INTERRUPTED,
                completed_waypoints=2,
                interruption_reason="GPS fix lost",
                created_at=local(18, 8, 0),
                started_at=local(18, 8, 1),
                ended_at=local(18, 8, 4),
            )
        )
        for i in range(200):  # 200 one-second samples; GPS lost for the last 20
            repo.record_telemetry(
                TelemetrySample(
                    time=local(18, 8, 1) + timedelta(seconds=i),
                    drone_id=drone.id,
                    mission_id=mission.id,
                    lat=28.0002 + i * 0.00001,
                    lon=77.0002,
                    altitude_m=25.0,
                    speed_mps=5.0,
                    heading_deg=0.0,
                    battery_pct=100 - i * 0.05 if i < 150 else 92.55 + (i - 150) * 0.001,
                    est_remaining_sec=1700 - i,
                    gps_fix=i < 180,
                    warnings=["GPS_LOST"] if i >= 180 else [],
                )
            )
        return drone, mission

    def actor(self, role: Role = Role.VIEWER) -> TokenPayload:
        return TokenPayload(
            sub=str(uuid4()),
            username="tester",
            role=role,
            property_ids=[str(self.prop.id)],
            exp=4_102_444_800,
        )

    def tools(self, role: Role = Role.VIEWER) -> dict[str, Any]:
        kit = SurveillanceToolkit(self.conn, self.actor(role), clock=lambda: NOW)
        return {name: _json_tool(t) for name, t in kit.build_tools().items()}


def _json_tool(tool: Any) -> Callable[..., dict[str, Any]]:
    """Call a LangChain tool with keyword arguments and decode its JSON result."""

    def invoke(**kwargs: Any) -> dict[str, Any]:
        return json.loads(tool.invoke(kwargs))

    return invoke
