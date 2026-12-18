"""Alert management, notification, and user/RBAC schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from surveillance.core.security import Role
from surveillance.schemas.vision import ClassificationLabel


def _now() -> datetime:
    return datetime.now(UTC)


class AlertPriority(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"

    @property
    def rank(self) -> int:
        """Numeric severity for comparisons: LOW=1, MEDIUM=2, HIGH=3."""
        return {"LOW": 1, "MEDIUM": 2, "HIGH": 3}[self.value]


class AlertStatus(StrEnum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    ESCALATED = "escalated"
    RESOLVED = "resolved"
    SUPPRESSED = "suppressed"  # closed by a human as a false positive / not actionable

    @property
    def is_active(self) -> bool:
        return self in (AlertStatus.OPEN, AlertStatus.ACKNOWLEDGED, AlertStatus.ESCALATED)


ACTIVE_ALERT_STATUSES = tuple(s for s in AlertStatus if s.is_active)


class AlertSource(StrEnum):
    ACTIVITY = "activity"  # raised from an activity classification
    DRONE_SAFETY = "drone_safety"  # raised from a deterministic flight-safety action


class Alert(BaseModel):
    """Structured alert with evidence, telemetry snapshot, and review action."""

    id: UUID = Field(default_factory=uuid4)
    property_id: UUID
    source: AlertSource = Field(default=AlertSource.ACTIVITY)
    zone_id: UUID | None = None
    classification_id: UUID | None = None
    activity_event_id: UUID | None = None
    drone_id: UUID | None = None
    mission_id: UUID | None = None
    dedup_key: str
    classification: ClassificationLabel | None = None
    priority: AlertPriority
    status: AlertStatus = Field(default=AlertStatus.OPEN)
    confidence: float = Field(ge=0.0, le=1.0)
    title: str
    description: str
    reason: str
    recommended_action: str
    evidence_refs: list[str] = Field(default_factory=list)
    telemetry_snapshot: dict[str, Any] = Field(default_factory=dict)
    occurrence_count: int = Field(default=1, ge=1)
    escalation_level: int = Field(default=0, ge=0)
    acknowledged_by: str | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    last_seen_at: datetime = Field(default_factory=_now)
    escalated_at: datetime | None = None
    resolved_at: datetime | None = None


class AlertEvent(BaseModel):
    """One entry in an alert's history (created, suppressed duplicate, acknowledged, ...)."""

    id: UUID = Field(default_factory=uuid4)
    alert_id: UUID
    property_id: UUID
    time: datetime = Field(default_factory=_now)
    action: str
    actor: str
    details: dict[str, Any] = Field(default_factory=dict)


class NotificationChannelType(StrEnum):
    IN_APP = "in_app"
    EMAIL = "email"
    WEBHOOK = "webhook"


class NotificationTrigger(StrEnum):
    CREATED = "created"
    UPGRADED = "upgraded"  # severity increased
    EVIDENCE_UPDATED = "evidence_updated"  # materially stronger evidence
    ESCALATED = "escalated"


class NotificationPreference(BaseModel):
    """Where and when a user wants to be notified. ``property_id=None`` means all properties."""

    id: UUID = Field(default_factory=uuid4)
    user_id: UUID
    property_id: UUID | None = None
    channel: NotificationChannelType
    target: str | None = None  # email address or webhook URL; unused for in-app
    min_priority: AlertPriority = Field(default=AlertPriority.LOW)
    notify_on_escalation: bool = Field(default=True)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=_now)


class Notification(BaseModel):
    """A delivery attempt to one user over one channel. In-app rows form the user's inbox."""

    id: UUID = Field(default_factory=uuid4)
    alert_id: UUID
    property_id: UUID
    user_id: UUID
    channel: NotificationChannelType
    target: str | None = None
    trigger: NotificationTrigger
    title: str
    body: str
    status: str  # "sent" | "failed"
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    read_at: datetime | None = None


class UserAccount(BaseModel):
    """Authorized user account with role and property scopes."""

    id: UUID = Field(default_factory=uuid4)
    username: str = Field(min_length=3, max_length=64)
    role: Role = Field(default=Role.VIEWER)
    property_ids: list[UUID] = Field(default_factory=list)
    is_active: bool = Field(default=True)
    created_at: datetime = Field(default_factory=_now)
