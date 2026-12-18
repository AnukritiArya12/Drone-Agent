"""Media, vision detection, activity, and anomaly classification schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class MediaType(StrEnum):
    VIDEO_CHUNK = "video_chunk"
    KEYFRAME = "keyframe"
    EVENT_CLIP = "event_clip"


class ActivityType(StrEnum):
    ENTRY = "entry"
    EXIT = "exit"
    TRANSIT = "transit"
    STATIONARY = "stationary"
    LOITERING = "loitering"
    ZONE_CROSSING = "zone_crossing"


class ClassificationLabel(StrEnum):
    NORMAL = "NORMAL"
    UNUSUAL = "UNUSUAL"
    SUSPICIOUS = "SUSPICIOUS"
    UNKNOWN = "UNKNOWN"
    DANGEROUS = "DANGEROUS"


class MediaAsset(BaseModel):
    """Metadata reference for stored video chunks and event keyframes."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    zone_id: UUID | None = None
    drone_id: UUID | None = None
    mission_id: UUID | None = None
    camera_id: str = Field(default="main_cam")
    media_type: MediaType
    storage_uri: str
    start_time: datetime
    end_time: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    altitude_m: float | None = None
    privacy_masked: bool = Field(default=True)
    processing_status: str = Field(default="pending")
    retention_until: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DetectedObject(BaseModel):
    """Single object detection with pseudonymous track ID and optional OCR overlay."""

    id: UUID = Field(default_factory=uuid4)
    media_asset_id: UUID
    frame_timestamp: datetime
    track_id: str
    object_class: str
    confidence: float = Field(ge=0.0, le=1.0)
    bbox: list[float] = Field(min_length=4, max_length=4)
    approx_gps: dict[str, float] | None = None
    ocr_telemetry: dict[str, Any] | None = None
    ocr_source: str | None = None
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class ActivityEvent(BaseModel):
    """Temporal activity event derived from tracked objects."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    zone_id: UUID
    mission_id: UUID | None = None
    track_id: str
    object_class: str
    activity_type: ActivityType
    start_time: datetime
    end_time: datetime
    duration_sec: float = Field(ge=0.0)
    direction_deg: float | None = None
    evidence_media_ids: list[UUID] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


class ActivityClassification(BaseModel):
    """Evidence-backed 5-class anomaly classification."""

    id: UUID = Field(default_factory=uuid4)
    activity_event_id: UUID
    classification: ClassificationLabel
    confidence: float = Field(ge=0.0, le=1.0)
    explanation: str
    supporting_factors: dict[str, Any] = Field(default_factory=dict)
    human_verified: bool = Field(default=False)
    human_override_label: ClassificationLabel | None = None
    verified_by: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class HistoricalBaseline(BaseModel):
    """Aggregated historical baseline for a property/zone/object/time bucket."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    zone_id: UUID
    window_type: str = Field(pattern="^(daily|weekly|monthly)$")
    hour_of_day: int = Field(ge=0, le=23)
    day_of_week: int | None = Field(default=None, ge=0, le=6)
    object_class: str
    mean_count: float = Field(ge=0.0)
    std_count: float = Field(ge=0.0)
    mean_dwell_sec: float = Field(ge=0.0)
    std_dwell_sec: float = Field(ge=0.0)
    sample_size: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
