"""Properties, overview, activity events with evidence, classification review, and media."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel

from surveillance.analytics.anomaly import AnomalyClassifier
from surveillance.api.deps import (
    READ_ROLES,
    REVIEW_ROLES,
    Actor,
    Db,
    RuntimeDep,
    audit,
    authorize,
)
from surveillance.core.security import Role
from surveillance.db.repositories import (
    AlertRepository,
    DroneRepository,
    EventRepository,
    PropertyRepository,
)
from surveillance.db.session import db_transaction
from surveillance.schemas.drone import MissionStatus
from surveillance.schemas.vision import ClassificationLabel

router = APIRouter(prefix="/properties", tags=["properties"])


def media_url(property_id: UUID | str, asset_id: UUID | str) -> str:
    return f"/api/v1/properties/{property_id}/media/{asset_id}"


@router.get("")
def list_properties(actor: Actor, conn: Db) -> list[dict]:
    allowed = None if actor.role == Role.ADMIN else actor.property_ids
    return [p.model_dump(mode="json") for p in PropertyRepository(conn).list_properties(allowed)]


@router.get("/{property_id}")
def get_property(property_id: UUID, actor: Actor, conn: Db) -> dict:
    authorize(actor, property_id, READ_ROLES)
    repo = PropertyRepository(conn)
    prop = repo.get_property(property_id)
    if prop is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Property not found.")
    return {
        **prop.model_dump(mode="json"),
        "zones": [z.model_dump(mode="json") for z in repo.list_zones(property_id)],
    }


@router.get("/{property_id}/overview")
def overview(property_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep) -> dict:
    """Headline numbers for the operations dashboard."""
    authorize(actor, property_id, READ_ROLES)
    alerts = AlertRepository(conn)
    drones = DroneRepository(conn)
    day_ago = datetime.now(UTC) - timedelta(hours=24)
    events = EventRepository(conn).query_activity_events(property_id, start_time=day_ago)
    fleet = []
    for drone in drones.list_drones(property_id):
        tel = drones.get_latest_telemetry(drone.id)
        fleet.append(
            {
                "id": str(drone.id),
                "callsign": drone.callsign,
                "status": drone.status.value,
                "battery_pct": tel.battery_pct if tel else None,
                "flying": runtime.runner.is_flying(drone.id),
            }
        )
    return {
        "active_alerts": alerts.count_active_by_priority(property_id),
        "recent_alerts": [
            a.model_dump(mode="json")
            for a in alerts.list_alerts(property_id, active_only=True, limit=5)
        ],
        "events_last_24h": len(events),
        "drones": fleet,
        "active_missions": len(drones.list_missions(property_id, status=MissionStatus.ACTIVE)),
        "interrupted_missions": len(
            drones.list_missions(property_id, status=MissionStatus.INTERRUPTED)
        ),
        "simulated_drones_only": True,
    }


@router.get("/{property_id}/events")
def list_events(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    zone_id: UUID | None = None,
    object_class: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict]:
    """Activity events (by start time) with their latest classification and evidence links."""
    authorize(actor, property_id, READ_ROLES)
    repo = EventRepository(conn)
    events = repo.query_activity_events(
        property_id,
        zone_id=zone_id,
        start_time=start,
        end_time=end,
        object_class=object_class,
        limit=limit,
    )
    classes = repo.get_latest_classifications([e.id for e in events])
    return [
        {
            **e.model_dump(mode="json"),
            "classification": classes[e.id].model_dump(mode="json") if e.id in classes else None,
            "evidence": [
                {"media_asset_id": str(m), "url": media_url(property_id, m)}
                for m in e.evidence_media_ids
            ],
        }
        for e in reversed(events)  # newest first for display
    ]


class ClassificationReview(BaseModel):
    corrected_label: ClassificationLabel | None = None


@router.post("/{property_id}/classifications/{classification_id}/review")
def review_classification(
    property_id: UUID, classification_id: UUID, body: ClassificationReview, actor: Actor, conn: Db
) -> dict:
    """Human verification of a classification, with an optional corrected label."""
    authorize(actor, property_id, REVIEW_ROLES)
    row = conn.execute(
        """
        SELECT c.id FROM activity_classifications c
        JOIN activity_events e ON e.id = c.activity_event_id
        WHERE c.id = ? AND e.property_id = ?
        """,
        (str(classification_id), str(property_id)),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Classification not found.")
    with db_transaction(conn):
        AnomalyClassifier(conn).verify_classification(
            classification_id, actor.username, body.corrected_label
        )
    audit(
        conn,
        actor,
        "classification.review",
        "activity_classification",
        str(classification_id),
        property_id,
        {"corrected_label": str(body.corrected_label)},
    )
    return {"classification_id": str(classification_id), "verified_by": actor.username}


@router.get("/{property_id}/media/{asset_id}")
def get_media(
    property_id: UUID, asset_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep
) -> Response:
    """Stream a stored evidence keyframe. Access is property-scoped and audit-logged."""
    authorize(actor, property_id, READ_ROLES)
    asset = EventRepository(conn).get_media_asset(property_id, asset_id)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found.")
    try:
        data = runtime.media_store.read_bytes(asset.storage_uri, property_id)
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media file is no longer stored.") from exc
    audit(conn, actor, "media.view", "media_asset", str(asset_id), property_id)
    media_type = (
        "image/jpeg"
        if asset.storage_uri.lower().endswith((".jpg", ".jpeg"))
        else "application/octet-stream"
    )
    return Response(
        content=data, media_type=media_type, headers={"Cache-Control": "private, no-store"}
    )
