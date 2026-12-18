"""Property and monitoring zone repository using simple SQLite SQL."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from uuid import UUID

from surveillance.core.timeutil import utc_iso
from surveillance.schemas.property import (
    GeoPolygon,
    MonitoringZone,
    PatrolScheduleConfig,
    Property,
    ZoneType,
)


class PropertyRepository:
    """Data access for properties and monitoring zones."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @staticmethod
    def _to_property(row: sqlite3.Row) -> Property:
        return Property(
            id=UUID(row["id"]),
            name=row["name"],
            boundary=GeoPolygon(**json.loads(row["boundary_geojson"])),
            timezone=row["timezone"],
            retention_days=row["retention_days"],
            schedule=PatrolScheduleConfig(**json.loads(row["schedule_config"])),
            metadata=json.loads(row["metadata_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _to_zone(row: sqlite3.Row) -> MonitoringZone:
        mask_raw = row["privacy_mask_geojson"]
        return MonitoringZone(
            id=UUID(row["id"]),
            property_id=UUID(row["property_id"]),
            name=row["name"],
            zone_type=ZoneType(row["zone_type"]),
            polygon=GeoPolygon(**json.loads(row["polygon_geojson"])),
            monitored_classes=json.loads(row["monitored_classes"]),
            rules_config=json.loads(row["rules_config"]),
            privacy_mask=GeoPolygon(**json.loads(mask_raw)) if mask_raw else None,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def create_property(self, prop: Property) -> Property:
        self.conn.execute(
            """
            INSERT INTO properties (
                id, name, boundary_geojson, timezone, retention_days,
                schedule_config, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(prop.id),
                prop.name,
                prop.boundary.model_dump_json(),
                prop.timezone,
                prop.retention_days,
                prop.schedule.model_dump_json(),
                json.dumps(prop.metadata),
                utc_iso(prop.created_at),
                utc_iso(prop.updated_at),
            ),
        )
        return prop

    def get_property(self, property_id: UUID | str) -> Property | None:
        row = self.conn.execute(
            "SELECT * FROM properties WHERE id = ?", (str(property_id),)
        ).fetchone()
        return self._to_property(row) if row else None

    def list_properties(self, allowed_ids: list[str] | None = None) -> list[Property]:
        if allowed_ids is not None:
            if not allowed_ids:
                return []
            placeholders = ",".join("?" for _ in allowed_ids)
            rows = self.conn.execute(
                f"SELECT * FROM properties WHERE id IN ({placeholders}) ORDER BY created_at",
                tuple(allowed_ids),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM properties ORDER BY created_at").fetchall()
        return [self._to_property(r) for r in rows]

    def update_property(self, property_id: UUID | str, **updates) -> Property | None:
        existing = self.get_property(property_id)
        if not existing:
            return None
        name = updates.get("name") or existing.name
        retention_days = updates.get("retention_days") or existing.retention_days
        boundary = updates.get("boundary") or existing.boundary
        schedule = updates.get("schedule") or existing.schedule
        updated_at = utc_iso(datetime.now(UTC))

        self.conn.execute(
            """
            UPDATE properties
            SET name = ?, boundary_geojson = ?, retention_days = ?,
                schedule_config = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                name,
                boundary.model_dump_json()
                if isinstance(boundary, GeoPolygon)
                else json.dumps(boundary),
                retention_days,
                schedule.model_dump_json()
                if isinstance(schedule, PatrolScheduleConfig)
                else json.dumps(schedule),
                updated_at,
                str(property_id),
            ),
        )
        return self.get_property(property_id)

    def add_zone(self, zone: MonitoringZone) -> MonitoringZone:
        self.conn.execute(
            """
            INSERT INTO monitoring_zones (
                id, property_id, name, zone_type, polygon_geojson,
                monitored_classes, rules_config, privacy_mask_geojson,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(zone.id),
                str(zone.property_id),
                zone.name,
                zone.zone_type.value,
                zone.polygon.model_dump_json(),
                json.dumps(zone.monitored_classes),
                json.dumps(zone.rules_config),
                zone.privacy_mask.model_dump_json() if zone.privacy_mask else None,
                utc_iso(zone.created_at),
                utc_iso(zone.updated_at),
            ),
        )
        return zone

    def list_zones(self, property_id: UUID | str) -> list[MonitoringZone]:
        rows = self.conn.execute(
            "SELECT * FROM monitoring_zones WHERE property_id = ? ORDER BY name",
            (str(property_id),),
        ).fetchall()
        return [self._to_zone(r) for r in rows]

    def get_zone(self, property_id: UUID | str, zone_id: UUID | str) -> MonitoringZone | None:
        row = self.conn.execute(
            "SELECT * FROM monitoring_zones WHERE id = ? AND property_id = ?",
            (str(zone_id), str(property_id)),
        ).fetchone()
        return self._to_zone(row) if row else None
