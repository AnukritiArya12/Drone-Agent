"""Drone, patrol mission, and 1 Hz telemetry schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class DroneStatus(StrEnum):
    IDLE = "idle"
    PATROLLING = "patrolling"
    RETURNING = "returning"
    CHARGING = "charging"
    OFFLINE = "offline"
    ERROR = "error"


class MissionStatus(StrEnum):
    PLANNED = "planned"
    APPROVED = "approved"
    ACTIVE = "active"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    ABORTED = "aborted"


class TriggerType(StrEnum):
    SCHEDULED = "scheduled"
    EVENT = "event"
    MANUAL = "manual"


class DroneCapabilities(BaseModel):
    """Manufacturer limits and hardware capabilities used by the SafetyValidator."""

    max_altitude_m: float = Field(default=120.0, gt=0)
    max_speed_mps: float = Field(default=15.0, gt=0)
    max_flight_time_sec: int = Field(default=1800, gt=0)
    min_rth_battery_pct: float = Field(default=20.0, ge=10.0, le=50.0)
    camera_hfov_deg: float = Field(default=70.0, gt=0, lt=180)
    has_thermal: bool = Field(default=False)


class Drone(BaseModel):
    """Registered drone or monitoring device."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    callsign: str = Field(min_length=1, max_length=64)
    model: str = Field(default="Simulated-Quad-v1")
    adapter_type: str = Field(default="simulated")
    capabilities: DroneCapabilities = Field(default_factory=DroneCapabilities)
    status: DroneStatus = Field(default=DroneStatus.IDLE)
    home_lat: float
    home_lon: float
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Waypoint(BaseModel):
    """A single patrol waypoint. Altitude and speed are set per mission."""

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    zone_id: UUID | None = None
    hover_sec: float = Field(default=0.0, ge=0.0)


class PatrolMission(BaseModel):
    """Autonomous patrol mission plan and execution state.

    ``completed_waypoints`` counts waypoints already reached, so ``waypoints[completed:]``
    is the remaining work when a mission is interrupted and later resumed.
    """

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    drone_id: UUID
    zone_ids: list[UUID] = Field(default_factory=list)
    trigger_type: TriggerType = Field(default=TriggerType.SCHEDULED)
    waypoints: list[Waypoint] = Field(default_factory=list)
    altitude_m: float = Field(default=25.0, ge=5.0)
    speed_mps: float = Field(default=5.0, ge=1.0)
    status: MissionStatus = Field(default=MissionStatus.PLANNED)
    safety_approved: bool = Field(default=False)
    completed_waypoints: int = Field(default=0, ge=0)
    interruption_reason: str | None = None
    approved_by: str | None = None
    parent_mission_id: UUID | None = None
    plan_summary: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def remaining_waypoints(self) -> list[Waypoint]:
        return self.waypoints[self.completed_waypoints :]


class TelemetrySample(BaseModel):
    """~1 Hz drone operational telemetry snapshot (from the flight controller, not OCR)."""

    time: datetime = Field(default_factory=lambda: datetime.now(UTC))
    drone_id: UUID
    mission_id: UUID | None = None
    lat: float = Field(ge=-90, le=90)  # bounds also reject NaN from a faulty receiver
    lon: float = Field(ge=-180, le=180)
    altitude_m: float = Field(ge=0.0)
    speed_mps: float = Field(ge=0.0)
    heading_deg: float = Field(ge=0.0, lt=360.0)
    battery_pct: float = Field(ge=0.0, le=100.0)
    est_remaining_sec: int = Field(ge=0)
    flight_duration_sec: int = Field(default=0, ge=0)
    camera_ok: bool = Field(default=True)
    connectivity_ok: bool = Field(default=True)
    gps_fix: bool = Field(default=True)
    charging_state: str = Field(default="discharging")
    docking_state: str = Field(default="undocked")
    warnings: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)
