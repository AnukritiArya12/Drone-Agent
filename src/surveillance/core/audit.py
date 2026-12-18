"""Immutable audit logging helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class AuditRecord(BaseModel):
    """Structured audit log entry."""

    id: UUID = Field(default_factory=uuid4)
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    property_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
