"""Drone, patrol mission, and telemetry repository using simple SQLite SQL."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from uuid import UUID

from surveillance.core.timeutil import utc_iso, utc_iso_or_none
from surveillance.schemas.drone import (
    Drone,
    DroneCapabilities,
    DroneStatus,
    MissionStatus,
    PatrolMission,
    TelemetrySample,
    TriggerType,
    Waypoint,
)


class DroneRepository:
    """Data access for drones, patrol missions, and ~1 Hz telemetry."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ mapping helpers

    @staticmethod
    def _to_drone(row: sqlite3.Row) -> Drone:
        return Drone(
            id=UUID(row["id"]),
            property_id=UUID(row["property_id"]),
            callsign=row["callsign"],
            model=row["model"],
            adapter_type=row["adapter_type"],
            capabilities=DroneCapabilities(**json.loads(row["capabilities"])),
            status=DroneStatus(row["status"]),
            home_lat=row["home_lat"],
            home_lon=row["home_lon"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _to_mission(row: sqlite3.Row) -> PatrolMission:
        parent = row["parent_mission_id"]
        return PatrolMission(
            id=UUID(row["id"]),
            property_id=UUID(row["property_id"]),
            drone_id=UUID(row["drone_id"]),
            zone_ids=[UUID(z) for z in json.loads(row["zone_ids"])],
            trigger_type=TriggerType(row["trigger_type"]),
            waypoints=[Waypoint(**w) for w in json.loads(row["waypoints"])],
            altitude_m=row["altitude_m"],
            speed_mps=row["speed_mps"],
            status=MissionStatus(row["status"]),
            safety_approved=bool(row["safety_approved"]),
            completed_waypoints=row["completed_waypoints"],
            interruption_reason=row["interruption_reason"],
            approved_by=row["approved_by"],
            parent_mission_id=UUID(parent) if parent else None,
            plan_summary=json.loads(row["plan_summary"]),
            started_at=datetime.fromisoformat(row["started_at"]) if row["started_at"] else None,
            ended_at=datetime.fromisoformat(row["ended_at"]) if row["ended_at"] else None,
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _to_telemetry(row: sqlite3.Row) -> TelemetrySample:
        return TelemetrySample(
            time=datetime.fromisoformat(row["time"]),
            drone_id=UUID(row["drone_id"]),
            mission_id=UUID(row["mission_id"]) if row["mission_id"] else None,
            lat=row["lat"],
            lon=row["lon"],
            altitude_m=row["altitude_m"],
            speed_mps=row["speed_mps"],
            heading_deg=row["heading_deg"],
            battery_pct=row["battery_pct"],
            est_remaining_sec=row["est_remaining_sec"],
            flight_duration_sec=row["flight_duration_sec"],
            camera_ok=bool(row["camera_ok"]),
            connectivity_ok=bool(row["connectivity_ok"]),
            gps_fix=bool(row["gps_fix"]),
            charging_state=row["charging_state"],
            docking_state=row["docking_state"],
            warnings=json.loads(row["warnings"]),
            extra=json.loads(row["extra"]),
        )

    # ------------------------------------------------------------------ drones

    def register_drone(self, drone: Drone) -> Drone:
        self.conn.execute(
            """
            INSERT INTO drones (
                id, property_id, callsign, model, adapter_type,
                capabilities, status, home_lat, home_lon, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(drone.id),
                str(drone.property_id),
                drone.callsign,
                drone.model,
                drone.adapter_type,
                drone.capabilities.model_dump_json(),
                drone.status.value,
                drone.home_lat,
                drone.home_lon,
                utc_iso(drone.created_at),
            ),
        )
        return drone

    def get_drone(self, property_id: UUID | str, drone_id: UUID | str) -> Drone | None:
        row = self.conn.execute(
            "SELECT * FROM drones WHERE id = ? AND property_id = ?",
            (str(drone_id), str(property_id)),
        ).fetchone()
        return self._to_drone(row) if row else None

    def list_drones(self, property_id: UUID | str) -> list[Drone]:
        rows = self.conn.execute(
            "SELECT * FROM drones WHERE property_id = ? ORDER BY callsign", (str(property_id),)
        ).fetchall()
        return [self._to_drone(r) for r in rows]

    def update_drone_status(self, drone_id: UUID | str, status: DroneStatus) -> None:
        self.conn.execute(
            "UPDATE drones SET status = ? WHERE id = ?", (status.value, str(drone_id))
        )

    # ------------------------------------------------------------------ missions

    def create_mission(self, mission: PatrolMission) -> PatrolMission:
        self.conn.execute(
            """
            INSERT INTO patrol_missions (
                id, property_id, drone_id, zone_ids, trigger_type, waypoints,
                altitude_m, speed_mps, status, safety_approved, completed_waypoints,
                interruption_reason, approved_by, parent_mission_id, plan_summary,
                started_at, ended_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(mission.id),
                str(mission.property_id),
                str(mission.drone_id),
                json.dumps([str(z) for z in mission.zone_ids]),
                mission.trigger_type.value,
                self._waypoints_json(mission),
                mission.altitude_m,
                mission.speed_mps,
                mission.status.value,
                int(mission.safety_approved),
                mission.completed_waypoints,
                mission.interruption_reason,
                mission.approved_by,
                str(mission.parent_mission_id) if mission.parent_mission_id else None,
                json.dumps(mission.plan_summary, default=str),
                utc_iso_or_none(mission.started_at),
                utc_iso_or_none(mission.ended_at),
                utc_iso(mission.created_at),
            ),
        )
        return mission

    def save_mission_state(self, mission: PatrolMission) -> PatrolMission:
        """Persist the mutable execution state of an existing mission."""
        self.conn.execute(
            """
            UPDATE patrol_missions
            SET status = ?, safety_approved = ?, completed_waypoints = ?,
                interruption_reason = ?, approved_by = ?, plan_summary = ?,
                started_at = ?, ended_at = ?
            WHERE id = ? AND property_id = ?
            """,
            (
                mission.status.value,
                int(mission.safety_approved),
                mission.completed_waypoints,
                mission.interruption_reason,
                mission.approved_by,
                json.dumps(mission.plan_summary, default=str),
                utc_iso_or_none(mission.started_at),
                utc_iso_or_none(mission.ended_at),
                str(mission.id),
                str(mission.property_id),
            ),
        )
        return mission

    def update_mission_status(
        self,
        mission_id: UUID | str,
        status: MissionStatus,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
    ) -> PatrolMission | None:
        self.conn.execute(
            """
            UPDATE patrol_missions
            SET status = ?,
                started_at = COALESCE(?, started_at),
                ended_at = COALESCE(?, ended_at)
            WHERE id = ?
            """,
            (
                status.value,
                utc_iso_or_none(started_at),
                utc_iso_or_none(ended_at),
                str(mission_id),
            ),
        )
        row = self.conn.execute(
            "SELECT * FROM patrol_missions WHERE id = ?", (str(mission_id),)
        ).fetchone()
        return self._to_mission(row) if row else None

    def get_mission(self, property_id: UUID | str, mission_id: UUID | str) -> PatrolMission | None:
        row = self.conn.execute(
            "SELECT * FROM patrol_missions WHERE id = ? AND property_id = ?",
            (str(mission_id), str(property_id)),
        ).fetchone()
        return self._to_mission(row) if row else None

    def list_missions(
        self,
        property_id: UUID | str,
        status: MissionStatus | None = None,
        drone_id: UUID | str | None = None,
        limit: int = 50,
        created_since: datetime | None = None,
        created_until: datetime | None = None,
    ) -> list[PatrolMission]:
        """List missions for a property, newest first (``created_at`` in ``[since, until)``)."""
        sql = "SELECT * FROM patrol_missions WHERE property_id = ?"
        params: list[str | int] = [str(property_id)]
        if created_since:
            sql += " AND created_at >= ?"
            params.append(utc_iso(created_since))
        if created_until:
            sql += " AND created_at < ?"
            params.append(utc_iso(created_until))
        if status:
            sql += " AND status = ?"
            params.append(status.value)
        if drone_id:
            sql += " AND drone_id = ?"
            params.append(str(drone_id))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [self._to_mission(r) for r in rows]

    def find_active_mission(
        self, property_id: UUID | str, drone_id: UUID | str
    ) -> PatrolMission | None:
        row = self.conn.execute(
            """
            SELECT * FROM patrol_missions
            WHERE property_id = ? AND drone_id = ? AND status = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (str(property_id), str(drone_id), MissionStatus.ACTIVE.value),
        ).fetchone()
        return self._to_mission(row) if row else None

    @staticmethod
    def _waypoints_json(mission: PatrolMission) -> str:
        return json.dumps([w.model_dump(mode="json") for w in mission.waypoints])

    # ------------------------------------------------------------------ telemetry

    def record_telemetry(self, sample: TelemetrySample) -> None:
        self.conn.execute(
            """
            INSERT INTO drone_telemetry (
                time, drone_id, mission_id, lat, lon, altitude_m, speed_mps,
                heading_deg, battery_pct, est_remaining_sec, flight_duration_sec,
                camera_ok, connectivity_ok, gps_fix, charging_state, docking_state,
                warnings, extra
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_iso(sample.time),
                str(sample.drone_id),
                str(sample.mission_id) if sample.mission_id else None,
                sample.lat,
                sample.lon,
                sample.altitude_m,
                sample.speed_mps,
                sample.heading_deg,
                sample.battery_pct,
                sample.est_remaining_sec,
                sample.flight_duration_sec,
                int(sample.camera_ok),
                int(sample.connectivity_ok),
                int(sample.gps_fix),
                sample.charging_state,
                sample.docking_state,
                json.dumps(sample.warnings),
                json.dumps(sample.extra),
            ),
        )

    def get_latest_telemetry(self, drone_id: UUID | str) -> TelemetrySample | None:
        row = self.conn.execute(
            """
            SELECT * FROM drone_telemetry
            WHERE drone_id = ?
            ORDER BY time DESC, id DESC
            LIMIT 1
            """,
            (str(drone_id),),
        ).fetchone()
        return self._to_telemetry(row) if row else None

    def get_telemetry_at(self, drone_id: UUID | str, at: datetime) -> TelemetrySample | None:
        """The last telemetry sample recorded at or before ``at`` (for alert snapshots)."""
        row = self.conn.execute(
            """
            SELECT * FROM drone_telemetry
            WHERE drone_id = ? AND time <= ?
            ORDER BY time DESC, id DESC
            LIMIT 1
            """,
            (str(drone_id), utc_iso(at)),
        ).fetchone()
        return self._to_telemetry(row) if row else None

    def list_mission_telemetry(
        self, mission_id: UUID | str, limit: int | None = 3600
    ) -> list[TelemetrySample]:
        """Telemetry samples recorded during a mission, oldest first."""
        rows = self.conn.execute(
            """
            SELECT * FROM drone_telemetry
            WHERE mission_id = ?
            ORDER BY time, id
            LIMIT ?
            """,
            (str(mission_id), -1 if limit is None else int(limit)),
        ).fetchall()
        return [self._to_telemetry(r) for r in rows]
