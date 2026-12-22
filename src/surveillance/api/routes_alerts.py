"""Alert triage endpoints, notification inbox, and notification preferences."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from surveillance.api.deps import READ_ROLES, Actor, Db, RuntimeDep, alert_service, authorize
from surveillance.api.routes_properties import media_url
from surveillance.core.security import Role
from surveillance.db.repositories import (
    AlertRepository,
    EventRepository,
    NotificationRepository,
)
from surveillance.db.session import db_transaction
from surveillance.schemas.alerts import (
    AlertPriority,
    AlertStatus,
    NotificationChannelType,
    NotificationPreference,
)
from surveillance.schemas.vision import ClassificationLabel

router = APIRouter(tags=["alerts & notifications"])


class NoteRequest(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


class RequiredNoteRequest(BaseModel):
    note: str = Field(min_length=3, max_length=2000)


class SuppressRequest(RequiredNoteRequest):
    corrected_label: ClassificationLabel | None = None


class EscalateRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


# ---------------------------------------------------------------------- alerts


@router.get("/properties/{property_id}/alerts")
def list_alerts(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    priority: AlertPriority | None = None,
    alert_status: Annotated[AlertStatus | None, Query(alias="status")] = None,
    zone_id: UUID | None = None,
    active_only: bool = False,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict]:
    authorize(actor, property_id, READ_ROLES)
    alerts = AlertRepository(conn).list_alerts(
        property_id,
        priority=priority,
        status=alert_status,
        zone_id=zone_id,
        active_only=active_only,
        since=since,
        until=until,
        limit=limit,
    )
    return [a.model_dump(mode="json") for a in alerts]


@router.get("/properties/{property_id}/alerts/{alert_id}")
def get_alert(property_id: UUID, alert_id: UUID, actor: Actor, conn: Db) -> dict:
    """Alert with full history, evidence links, and notification delivery summary."""
    authorize(actor, property_id, READ_ROLES)
    repo = AlertRepository(conn)
    alert = repo.get_alert(property_id, alert_id)
    if alert is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Alert not found.")
    events = EventRepository(conn)
    evidence = []
    for ref in alert.evidence_refs:
        asset = events.get_media_asset(property_id, ref)
        evidence.append(
            {
                "media_asset_id": ref,
                "available": asset is not None,
                "captured_at": asset.start_time.isoformat() if asset else None,
                "url": media_url(property_id, ref) if asset else None,
            }
        )
    deliveries = NotificationRepository(conn).list_for_alert(alert_id)
    return {
        **alert.model_dump(mode="json"),
        "history": [e.model_dump(mode="json") for e in repo.list_events(property_id, alert_id)],
        "evidence": evidence,
        "notifications": {
            "sent": sum(1 for n in deliveries if n.status == "sent"),
            "failed": sum(1 for n in deliveries if n.status == "failed"),
        },
    }


@router.post("/properties/{property_id}/alerts/{alert_id}/acknowledge")
def acknowledge(
    property_id: UUID,
    alert_id: UUID,
    body: NoteRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    return (
        alert_service(conn, runtime)
        .acknowledge(actor, property_id, alert_id, body.note)
        .model_dump(mode="json")
    )


@router.post("/properties/{property_id}/alerts/{alert_id}/resolve")
def resolve(
    property_id: UUID,
    alert_id: UUID,
    body: RequiredNoteRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    return (
        alert_service(conn, runtime)
        .resolve(actor, property_id, alert_id, body.note)
        .model_dump(mode="json")
    )


@router.post("/properties/{property_id}/alerts/{alert_id}/suppress")
def suppress(
    property_id: UUID,
    alert_id: UUID,
    body: SuppressRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    """Close as a false positive; optionally correct the underlying classification."""
    service = alert_service(conn, runtime)
    return service.suppress(
        actor, property_id, alert_id, body.note, body.corrected_label
    ).model_dump(mode="json")


@router.post("/properties/{property_id}/alerts/{alert_id}/escalate")
def escalate(
    property_id: UUID,
    alert_id: UUID,
    body: EscalateRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    return (
        alert_service(conn, runtime)
        .escalate(actor, property_id, alert_id, body.reason)
        .model_dump(mode="json")
    )


# ---------------------------------------------------------------------- notifications


@router.get("/notifications")
def inbox(
    actor: Actor,
    conn: Db,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    """The caller's in-app notifications, newest first."""
    notes = NotificationRepository(conn).list_for_user(
        actor.sub, unread_only=unread_only, channel=NotificationChannelType.IN_APP, limit=limit
    )
    return [n.model_dump(mode="json") for n in notes]


@router.post("/notifications/{notification_id}/read", status_code=status.HTTP_204_NO_CONTENT)
def mark_read(notification_id: UUID, actor: Actor, conn: Db) -> None:
    with db_transaction(conn):
        if not NotificationRepository(conn).mark_read(actor.sub, notification_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unread notification not found.")


class PreferenceIn(BaseModel):
    channel: NotificationChannelType
    target: str | None = Field(default=None, max_length=500)
    property_id: UUID | None = None
    min_priority: AlertPriority = AlertPriority.LOW
    notify_on_escalation: bool = True
    enabled: bool = True


@router.get("/notification-preferences")
def get_preferences(actor: Actor, conn: Db) -> list[dict]:
    return [
        p.model_dump(mode="json") for p in NotificationRepository(conn).list_preferences(actor.sub)
    ]


@router.put("/notification-preferences")
def put_preferences(
    body: list[PreferenceIn], actor: Actor, conn: Db, runtime: RuntimeDep
) -> list[dict]:
    """Replace the caller's preferences. An empty list restores the default (in-app, all)."""
    if len(body) > 20:
        raise ValueError("At most 20 notification preferences are allowed.")
    dispatcher = alert_service(conn, runtime).dispatcher
    prefs = []
    for item in body:
        if item.property_id is not None and actor.role != Role.ADMIN:
            authorize(actor, item.property_id, READ_ROLES)
        pref = NotificationPreference(user_id=UUID(actor.sub), **item.model_dump())
        dispatcher.validate_preference(pref)
        prefs.append(pref)
    with db_transaction(conn):
        saved = NotificationRepository(conn).replace_preferences(actor.sub, prefs)
    return [p.model_dump(mode="json") for p in saved]
