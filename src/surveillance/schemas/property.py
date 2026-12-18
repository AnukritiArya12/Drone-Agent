"""Property, geofence, and monitoring zone schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator

from surveillance.core.geometry import open_ring, point_in_polygon, ring_centroid


class ZoneType(StrEnum):
    """Configurable monitoring zone categories."""

    RESTRICTED = "restricted"
    SENSITIVE = "sensitive"
    ENTRY_EXIT = "entry_exit"
    PARKING = "parking"
    GENERAL = "general"


class GeoPolygon(BaseModel):
    """GeoJSON-compatible polygon ([lon, lat] rings) for boundaries and masks."""

    type: str = Field(default="Polygon")
    coordinates: list[list[list[float]]]

    @field_validator("coordinates")
    @classmethod
    def validate_polygon_rings(cls, v: list[list[list[float]]]) -> list[list[list[float]]]:
        if not v or len(v[0]) < 4:
            raise ValueError("Polygon outer ring must contain at least 4 [lon, lat] coordinates.")
        return v

    def outer_ring(self) -> list[tuple[float, float]]:
        """Outer ring as (lon, lat) vertices without the closing duplicate."""
        return open_ring([(p[0], p[1]) for p in self.coordinates[0]])

    def contains(self, lat: float, lon: float) -> bool:
        """True if the point lies inside the outer ring (holes are not supported)."""
        return point_in_polygon(lon, lat, self.outer_ring())

    def centroid(self) -> tuple[float, float]:
        """Approximate centroid as (lat, lon)."""
        lon, lat = ring_centroid(self.outer_ring())
        return lat, lon


class PatrolScheduleConfig(BaseModel):
    """Configurable patrol frequency and operational parameters per property/zone."""

    cron_expression: str = Field(default="0 */2 * * *")
    frequency_minutes: int = Field(default=120, ge=5)
    altitude_m: float = Field(default=25.0, ge=5.0, le=120.0)
    speed_mps: float = Field(default=5.0, ge=1.0, le=20.0)
    enabled: bool = Field(default=True)


class Property(BaseModel):
    """Authorized property configuration."""

    id: UUID = Field(default_factory=uuid4)
    name: str = Field(min_length=1, max_length=120)
    boundary: GeoPolygon
    timezone: str = Field(default="UTC")
    retention_days: int = Field(default=30, ge=1, le=3650)
    schedule: PatrolScheduleConfig = Field(default_factory=PatrolScheduleConfig)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MonitoringZone(BaseModel):
    """Sub-zone within an authorized property with configurable rules."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    name: str = Field(min_length=1, max_length=120)
    zone_type: ZoneType = Field(default=ZoneType.GENERAL)
    polygon: GeoPolygon
    monitored_classes: list[str] = Field(
        default_factory=lambda: ["car", "truck", "motorcycle", "person", "animal"]
    )
    rules_config: dict[str, Any] = Field(default_factory=dict)
    privacy_mask: GeoPolygon | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
