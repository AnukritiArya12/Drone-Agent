"""Media, detections, activity events, classifications, and baselines repository."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from surveillance.core.timeutil import utc_iso, utc_iso_or_none
from surveillance.schemas.vision import (
    ActivityClassification,
    ActivityEvent,
    ActivityType,
    ClassificationLabel,
    DetectedObject,
    HistoricalBaseline,
    MediaAsset,
    MediaType,
)

# The newest classification of each event (events may be re-classified).
_LATEST_CLASSIFICATION_JOIN = """
LEFT JOIN activity_classifications c ON c.id = (
    SELECT c2.id FROM activity_classifications c2
    WHERE c2.activity_event_id = e.id
    ORDER BY c2.created_at DESC, c2.rowid DESC
    LIMIT 1
)
"""


def _effective_label(override: str | None, model: str | None) -> ClassificationLabel | None:
    value = override or model
    return ClassificationLabel(value) if value else None


@dataclass(frozen=True)
class EventFact:
    """One activity event reduced to the fields reports aggregate over."""

    id: UUID
    zone_id: UUID
    object_class: str
    activity_type: ActivityType
    start_time: datetime
    duration_sec: float
    confidence: float
    evidence_media_ids: list[UUID]
    model_label: ClassificationLabel | None
    label: ClassificationLabel | None  # effective: human override wins
    human_verified: bool


class EventRepository:
    """Tenant-isolated SQLite data access for media, detections, activities, and baselines."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def add_media_asset(self, asset: MediaAsset) -> MediaAsset:
        self.conn.execute(
            """
            INSERT INTO media_assets (
                id, property_id, zone_id, drone_id, mission_id, camera_id,
                media_type, storage_uri, start_time, end_time, lat, lon,
                altitude_m, privacy_masked, processing_status, retention_until, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(asset.id),
                str(asset.property_id),
                str(asset.zone_id) if asset.zone_id else None,
                str(asset.drone_id) if asset.drone_id else None,
                str(asset.mission_id) if asset.mission_id else None,
                asset.camera_id,
                asset.media_type.value,
                asset.storage_uri,
                utc_iso(asset.start_time),
                utc_iso_or_none(asset.end_time),
                asset.lat,
                asset.lon,
                asset.altitude_m,
                int(asset.privacy_masked),
                asset.processing_status,
                utc_iso_or_none(asset.retention_until),
                utc_iso(asset.created_at),
            ),
        )
        return asset

    def list_media_assets(
        self,
        property_id: UUID | str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[MediaAsset]:
        sql = "SELECT * FROM media_assets WHERE property_id = ?"
        params: list[str] = [str(property_id)]
        if start_time:
            sql += " AND start_time >= ?"
            params.append(utc_iso(start_time))
        if end_time:
            sql += " AND start_time <= ?"
            params.append(utc_iso(end_time))
        sql += " ORDER BY start_time"
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [self._to_media(r) for r in rows]

    def get_media_asset(self, property_id: UUID | str, asset_id: UUID | str) -> MediaAsset | None:
        row = self.conn.execute(
            "SELECT * FROM media_assets WHERE id = ? AND property_id = ?",
            (str(asset_id), str(property_id)),
        ).fetchone()
        return self._to_media(row) if row else None

    def get_activity_event(
        self, property_id: UUID | str, event_id: UUID | str
    ) -> ActivityEvent | None:
        row = self.conn.execute(
            "SELECT * FROM activity_events WHERE id = ? AND property_id = ?",
            (str(event_id), str(property_id)),
        ).fetchone()
        return self._to_event(row) if row else None

    @staticmethod
    def _to_media(r: sqlite3.Row) -> MediaAsset:
        return MediaAsset(
            id=UUID(r["id"]),
            property_id=UUID(r["property_id"]),
            zone_id=UUID(r["zone_id"]) if r["zone_id"] else None,
            drone_id=UUID(r["drone_id"]) if r["drone_id"] else None,
            mission_id=UUID(r["mission_id"]) if r["mission_id"] else None,
            camera_id=r["camera_id"],
            media_type=MediaType(r["media_type"]),
            storage_uri=r["storage_uri"],
            start_time=datetime.fromisoformat(r["start_time"]),
            end_time=datetime.fromisoformat(r["end_time"]) if r["end_time"] else None,
            lat=r["lat"],
            lon=r["lon"],
            altitude_m=r["altitude_m"],
            privacy_masked=bool(r["privacy_masked"]),
            processing_status=r["processing_status"],
            retention_until=(
                datetime.fromisoformat(r["retention_until"]) if r["retention_until"] else None
            ),
            created_at=datetime.fromisoformat(r["created_at"]),
        )

    def add_detected_object(self, det: DetectedObject) -> DetectedObject:
        self.conn.execute(
            """
            INSERT INTO detected_objects (
                id, media_asset_id, frame_timestamp, track_id, object_class,
                confidence, bbox, approx_gps, ocr_telemetry, ocr_source, ocr_confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(det.id),
                str(det.media_asset_id),
                utc_iso(det.frame_timestamp),
                det.track_id,
                det.object_class,
                det.confidence,
                json.dumps(det.bbox),
                json.dumps(det.approx_gps) if det.approx_gps else None,
                json.dumps(det.ocr_telemetry) if det.ocr_telemetry else None,
                det.ocr_source,
                det.ocr_confidence,
            ),
        )
        return det

    def add_activity_event(self, event: ActivityEvent) -> ActivityEvent:
        self.conn.execute(
            """
            INSERT INTO activity_events (
                id, property_id, zone_id, mission_id, track_id, object_class,
                activity_type, start_time, end_time, duration_sec, direction_deg,
                evidence_media_ids, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(event.id),
                str(event.property_id),
                str(event.zone_id),
                str(event.mission_id) if event.mission_id else None,
                event.track_id,
                event.object_class,
                event.activity_type.value,
                utc_iso(event.start_time),
                utc_iso(event.end_time),
                event.duration_sec,
                event.direction_deg,
                json.dumps([str(m) for m in event.evidence_media_ids]),
                event.confidence,
            ),
        )
        return event

    def query_activity_events(
        self,
        property_id: UUID | str,
        zone_id: UUID | str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        object_class: str | None = None,
        limit: int | None = None,
        activity_type: ActivityType | None = None,
        label: ClassificationLabel | None = None,
    ) -> list[ActivityEvent]:
        """Events that *started* in ``[start_time, end_time)``, oldest first.

        The end is exclusive so consecutive periods (yesterday, today) never share an event.
        ``label`` filters on the effective label: a human override wins over the model label.
        """
        where, params = self._event_filters(
            property_id, zone_id, start_time, end_time, object_class, activity_type, label
        )
        sql = f"SELECT e.* FROM activity_events e {_LATEST_CLASSIFICATION_JOIN} WHERE {where}"
        sql += " ORDER BY e.start_time, e.id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [self._to_event(r) for r in rows]

    def list_event_facts(
        self,
        property_id: UUID | str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        zone_id: UUID | str | None = None,
        object_class: str | None = None,
        activity_type: ActivityType | None = None,
        label: ClassificationLabel | None = None,
    ) -> list[EventFact]:
        """Compact, uncapped rows for exact aggregation (counts, dwell statistics)."""
        where, params = self._event_filters(
            property_id, zone_id, start_time, end_time, object_class, activity_type, label
        )
        rows = self.conn.execute(
            f"""
            SELECT e.id, e.zone_id, e.object_class, e.activity_type, e.start_time,
                   e.duration_sec, e.confidence, e.evidence_media_ids,
                   c.classification, c.human_override_label, c.human_verified
            FROM activity_events e {_LATEST_CLASSIFICATION_JOIN}
            WHERE {where}
            ORDER BY e.start_time, e.id
            """,
            tuple(params),
        ).fetchall()
        return [
            EventFact(
                id=UUID(r["id"]),
                zone_id=UUID(r["zone_id"]),
                object_class=r["object_class"],
                activity_type=ActivityType(r["activity_type"]),
                start_time=datetime.fromisoformat(r["start_time"]),
                duration_sec=float(r["duration_sec"]),
                confidence=float(r["confidence"]),
                evidence_media_ids=[UUID(m) for m in json.loads(r["evidence_media_ids"])],
                model_label=ClassificationLabel(r["classification"])
                if r["classification"]
                else None,
                label=_effective_label(r["human_override_label"], r["classification"]),
                human_verified=bool(r["human_verified"]),
            )
            for r in rows
        ]

    @staticmethod
    def _event_filters(
        property_id: UUID | str,
        zone_id: UUID | str | None,
        start_time: datetime | None,
        end_time: datetime | None,
        object_class: str | None,
        activity_type: ActivityType | None,
        label: ClassificationLabel | None,
    ) -> tuple[str, list[str | int]]:
        clauses = ["e.property_id = ?"]
        params: list[str | int] = [str(property_id)]
        if zone_id:
            clauses.append("e.zone_id = ?")
            params.append(str(zone_id))
        if start_time:
            clauses.append("e.start_time >= ?")
            params.append(utc_iso(start_time))
        if end_time:
            clauses.append("e.start_time < ?")
            params.append(utc_iso(end_time))
        if object_class:
            clauses.append("e.object_class = ?")
            params.append(object_class)
        if activity_type:
            clauses.append("e.activity_type = ?")
            params.append(activity_type.value)
        if label:
            clauses.append("COALESCE(c.human_override_label, c.classification) = ?")
            params.append(label.value)
        return " AND ".join(clauses), params

    @staticmethod
    def _to_event(r: sqlite3.Row) -> ActivityEvent:
        return ActivityEvent(
            id=UUID(r["id"]),
            property_id=UUID(r["property_id"]),
            zone_id=UUID(r["zone_id"]),
            mission_id=UUID(r["mission_id"]) if r["mission_id"] else None,
            track_id=r["track_id"],
            object_class=r["object_class"],
            activity_type=ActivityType(r["activity_type"]),
            start_time=datetime.fromisoformat(r["start_time"]),
            end_time=datetime.fromisoformat(r["end_time"]),
            duration_sec=r["duration_sec"],
            direction_deg=r["direction_deg"],
            evidence_media_ids=[UUID(m) for m in json.loads(r["evidence_media_ids"])],
            confidence=r["confidence"],
        )

    def add_classification(self, cls: ActivityClassification) -> ActivityClassification:
        self.conn.execute(
            """
            INSERT INTO activity_classifications (
                id, activity_event_id, classification, confidence, explanation,
                supporting_factors, human_verified, human_override_label, verified_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(cls.id),
                str(cls.activity_event_id),
                cls.classification.value,
                cls.confidence,
                cls.explanation,
                json.dumps(cls.supporting_factors),
                int(cls.human_verified),
                cls.human_override_label.value if cls.human_override_label else None,
                cls.verified_by,
                utc_iso(cls.created_at),
            ),
        )
        return cls

    def upsert_baseline(self, baseline: HistoricalBaseline) -> HistoricalBaseline:
        existing = self.conn.execute(
            """
            SELECT id FROM historical_baselines
            WHERE property_id = ? AND zone_id = ? AND window_type = ?
              AND hour_of_day = ? AND object_class = ?
            """,
            (
                str(baseline.property_id),
                str(baseline.zone_id),
                baseline.window_type,
                baseline.hour_of_day,
                baseline.object_class,
            ),
        ).fetchone()
        if existing:
            self.conn.execute(
                """
                UPDATE historical_baselines
                SET mean_count = ?, std_count = ?, mean_dwell_sec = ?,
                    std_dwell_sec = ?, sample_size = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    baseline.mean_count,
                    baseline.std_count,
                    baseline.mean_dwell_sec,
                    baseline.std_dwell_sec,
                    baseline.sample_size,
                    utc_iso(baseline.updated_at),
                    existing["id"],
                ),
            )
        else:
            self.conn.execute(
                """
                INSERT INTO historical_baselines (
                    id, property_id, zone_id, window_type, hour_of_day, day_of_week,
                    object_class, mean_count, std_count, mean_dwell_sec, std_dwell_sec,
                    sample_size, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(baseline.id),
                    str(baseline.property_id),
                    str(baseline.zone_id),
                    baseline.window_type,
                    baseline.hour_of_day,
                    baseline.day_of_week,
                    baseline.object_class,
                    baseline.mean_count,
                    baseline.std_count,
                    baseline.mean_dwell_sec,
                    baseline.std_dwell_sec,
                    baseline.sample_size,
                    utc_iso(baseline.updated_at),
                ),
            )
        return baseline

    def get_classification_for_event(
        self, activity_event_id: UUID | str
    ) -> ActivityClassification | None:
        """Return the most recent classification of an event, if any."""
        row = self.conn.execute(
            """
            SELECT * FROM activity_classifications
            WHERE activity_event_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (str(activity_event_id),),
        ).fetchone()
        return self._to_classification(row) if row else None

    def get_latest_classifications(
        self, activity_event_ids: list[UUID]
    ) -> dict[UUID, ActivityClassification]:
        """Return the most recent classification per event in a single query."""
        if not activity_event_ids:
            return {}
        placeholders = ",".join("?" for _ in activity_event_ids)
        rows = self.conn.execute(
            f"""
            SELECT * FROM activity_classifications
            WHERE activity_event_id IN ({placeholders})
            ORDER BY created_at
            """,
            tuple(str(i) for i in activity_event_ids),
        ).fetchall()
        # Later rows overwrite earlier ones, leaving the newest classification per event.
        return {UUID(r["activity_event_id"]): self._to_classification(r) for r in rows}

    @staticmethod
    def _to_classification(row: sqlite3.Row) -> ActivityClassification:
        return ActivityClassification(
            id=UUID(row["id"]),
            activity_event_id=UUID(row["activity_event_id"]),
            classification=ClassificationLabel(row["classification"]),
            confidence=row["confidence"],
            explanation=row["explanation"],
            supporting_factors=json.loads(row["supporting_factors"]),
            human_verified=bool(row["human_verified"]),
            human_override_label=(
                ClassificationLabel(row["human_override_label"])
                if row["human_override_label"]
                else None
            ),
            verified_by=row["verified_by"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )
