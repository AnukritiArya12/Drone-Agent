"""Alert lifecycle: creation from classifications and drone safety events, duplicate
suppression, notifications, human review actions, and time-based escalation."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from surveillance.alerts.policy import AlertPolicy
from surveillance.analytics.anomaly import AnomalyClassifier
from surveillance.config import get_settings
from surveillance.core.audit import AuditRecord
from surveillance.core.security import Role, TokenPayload, authorize_property_access
from surveillance.core.timeutil import ensure_utc, to_local
from surveillance.db.repositories.alert_repo import AlertRepository
from surveillance.db.repositories.audit_repo import AuditRepository
from surveillance.db.repositories.drone_repo import DroneRepository
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.db.session import db_transaction
from surveillance.notifications.channels import channels_from_settings
from surveillance.notifications.dispatcher import NotificationDispatcher
from surveillance.schemas.alerts import (
    Alert,
    AlertEvent,
    AlertSource,
    AlertStatus,
    Notification,
    NotificationTrigger,
)
from surveillance.schemas.drone import Drone, PatrolMission, TelemetrySample
from surveillance.schemas.vision import ActivityClassification, ActivityEvent, ClassificationLabel

logger = logging.getLogger(__name__)

REVIEW_ROLES = {Role.REVIEWER, Role.OPERATOR, Role.ADMIN}
ESCALATE_ROLES = {Role.OPERATOR, Role.ADMIN}
SYSTEM_ACTOR = "system:alerts"


class AlertError(RuntimeError):
    """Raised when an alert action is not allowed in the alert's current state."""


class AlertAction(StrEnum):
    CREATED = "created"
    UPGRADED = "upgraded"
    EVIDENCE_UPDATED = "evidence_updated"
    DUPLICATE_SUPPRESSED = "duplicate_suppressed"
    NO_ALERT = "no_alert"


@dataclass
class AlertOutcome:
    action: AlertAction
    alert: Alert | None
    reason: str
    notifications: list[Notification] = field(default_factory=list)


class AlertService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        dispatcher: NotificationDispatcher | None = None,
        policy: AlertPolicy | None = None,
    ) -> None:
        settings = get_settings()
        self.conn = conn
        self.policy = policy or AlertPolicy()
        self.dispatcher = dispatcher or NotificationDispatcher(
            conn, channels_from_settings(settings), settings.dashboard_base_url
        )
        self.alerts = AlertRepository(conn)
        self.props = PropertyRepository(conn)
        self.drones = DroneRepository(conn)
        self.audit = AuditRepository(conn)

    # ------------------------------------------------------------------ alert creation

    def process_classification(
        self, event: ActivityEvent, classification: ActivityClassification
    ) -> AlertOutcome:
        """Create, update, or suppress an alert for one classified activity event."""
        prop = self.props.get_property(event.property_id)
        zone = self.props.get_zone(event.property_id, event.zone_id)
        if prop is None or zone is None:
            raise ValueError(f"Zone {event.zone_id} not found for property {event.property_id}.")

        label = classification.human_override_label or classification.classification
        priority = self.policy.priority_for(label, zone.zone_type)
        if priority is None:
            return AlertOutcome(AlertAction.NO_ALERT, None, f"{label.value} does not raise alerts.")

        local = to_local(event.start_time, prop.timezone)
        action_text = self.policy.recommended_actions[priority]
        if label == ClassificationLabel.DANGEROUS:
            action_text = f"{action_text} {self.policy.dangerous_note}"
        candidate = Alert(
            property_id=prop.id,
            source=AlertSource.ACTIVITY,
            zone_id=zone.id,
            classification_id=classification.id,
            activity_event_id=event.id,
            mission_id=event.mission_id,
            dedup_key=f"activity:{zone.id}:{event.object_class}",
            classification=label,
            priority=priority,
            confidence=classification.confidence,
            title=f"{label.value.title()} {event.object_class} {event.activity_type.value} "
            f"- {zone.name}",
            description=(
                f"{event.object_class} {event.activity_type.value} in zone '{zone.name}' "
                f"({zone.zone_type.value}) for {event.duration_sec:.0f}s from "
                f"{local:%Y-%m-%d %H:%M:%S} {prop.timezone}, track {event.track_id}."
            ),
            reason=classification.explanation,
            recommended_action=action_text,
            evidence_refs=[str(m) for m in event.evidence_media_ids],
            telemetry_snapshot=self._telemetry_snapshot(event),
            created_at=ensure_utc(event.start_time),
            updated_at=datetime.now(UTC),
            last_seen_at=ensure_utc(event.end_time),
        )
        window = timedelta(minutes=self.policy.dedup_window_minutes)
        existing = self.alerts.find_active_by_dedup_key(
            prop.id,
            candidate.dedup_key,
            seen_since=ensure_utc(event.start_time) - window,
            created_before=ensure_utc(event.end_time) + window,
        )
        details = {
            "activity_event_id": str(event.id),
            "classification_id": str(classification.id),
            "classification": label.value,
            "confidence": classification.confidence,
        }
        return self._create_or_merge(candidate, existing, details)

    def raise_drone_safety_alert(
        self,
        mission: PatrolMission,
        drone: Drone,
        safety_event: dict[str, Any],
        sample: TelemetrySample,
    ) -> AlertOutcome:
        """Alert humans when the safety rules sent a drone home or forced a landing."""
        action = str(safety_event["action"])
        priority = self.policy.drone_action_priority.get(action)
        if priority is None:
            return AlertOutcome(AlertAction.NO_ALERT, None, f"No alert policy for '{action}'.")
        readable = action.replace("_", " ")
        reasons = "; ".join(safety_event.get("reasons", [])) or readable
        candidate = Alert(
            property_id=mission.property_id,
            source=AlertSource.DRONE_SAFETY,
            drone_id=drone.id,
            mission_id=mission.id,
            dedup_key=f"drone:{drone.id}:{mission.id}:{action}",
            priority=priority,
            confidence=1.0,  # deterministic rule, not a model prediction
            title=f"Drone {drone.callsign}: {readable}",
            description=(
                f"Drone {drone.callsign} triggered '{readable}' during mission {mission.id} "
                f"at {sample.lat:.6f}, {sample.lon:.6f} with {sample.battery_pct:.1f}% battery."
            ),
            reason=reasons,
            recommended_action=self.policy.drone_recommended_action,
            telemetry_snapshot=self._snapshot_from_sample(sample),
            created_at=ensure_utc(sample.time),
            last_seen_at=ensure_utc(sample.time),
        )
        existing = self.alerts.find_active_by_dedup_key(mission.property_id, candidate.dedup_key)
        return self._create_or_merge(candidate, existing, {"safety_event": safety_event})

    # ------------------------------------------------------------------ human actions

    def acknowledge(
        self, actor: TokenPayload, property_id: UUID, alert_id: UUID, note: str | None = None
    ) -> Alert:
        alert = self._get_for_action(actor, property_id, alert_id, REVIEW_ROLES)
        if alert.status not in (AlertStatus.OPEN, AlertStatus.ESCALATED):
            raise AlertError(f"Only open or escalated alerts can be acknowledged ({alert.status}).")
        alert.status = AlertStatus.ACKNOWLEDGED
        alert.acknowledged_by = actor.username
        return self._save_with_history(alert, "acknowledged", actor, {"note": note})

    def resolve(self, actor: TokenPayload, property_id: UUID, alert_id: UUID, note: str) -> Alert:
        alert = self._get_for_action(actor, property_id, alert_id, REVIEW_ROLES)
        self._require_active(alert)
        if not note.strip():
            raise ValueError("A resolution note is required.")
        alert.status = AlertStatus.RESOLVED
        alert.resolved_by = actor.username
        alert.resolution_note = note.strip()
        alert.resolved_at = datetime.now(UTC)
        return self._save_with_history(alert, "resolved", actor, {"note": note})

    def suppress(
        self,
        actor: TokenPayload,
        property_id: UUID,
        alert_id: UUID,
        note: str,
        corrected_label: ClassificationLabel | None = None,
    ) -> Alert:
        """Close an alert as a false positive, optionally correcting the classification."""
        alert = self._get_for_action(actor, property_id, alert_id, REVIEW_ROLES)
        self._require_active(alert)
        if not note.strip():
            raise ValueError("A note explaining the suppression is required.")
        alert.status = AlertStatus.SUPPRESSED
        alert.resolved_by = actor.username
        alert.resolution_note = note.strip()
        alert.resolved_at = datetime.now(UTC)
        with db_transaction(self.conn):
            if corrected_label is not None and alert.classification_id is not None:
                AnomalyClassifier(self.conn).verify_classification(
                    alert.classification_id, actor.username, corrected_label
                )
            self._save_history_audit(
                alert,
                "suppressed",
                actor.username,
                actor.sub,
                {"note": note, "corrected_label": corrected_label},
            )
        return alert

    def escalate(
        self, actor: TokenPayload, property_id: UUID, alert_id: UUID, reason: str
    ) -> Alert:
        alert = self._get_for_action(actor, property_id, alert_id, ESCALATE_ROLES)
        self._require_active(alert)
        if not reason.strip():
            raise ValueError("An escalation reason is required.")
        return self._escalate(alert, actor.username, actor.sub, reason.strip())

    def run_auto_escalation(self, now: datetime | None = None) -> list[Alert]:
        """Escalate unacknowledged alerts that waited longer than the policy allows."""
        current = ensure_utc(now or datetime.now(UTC))
        escalated: list[Alert] = []
        for priority, minutes in self.policy.escalate_after_minutes.items():
            cutoff = current - timedelta(minutes=minutes)
            for alert in self.alerts.list_escalation_candidates(priority, cutoff):
                if alert.escalation_level >= self.policy.max_escalation_level:
                    continue
                reason = f"Not acknowledged within {minutes:g} minutes."
                escalated.append(self._escalate(alert, SYSTEM_ACTOR, SYSTEM_ACTOR, reason, current))
        return escalated

    # ------------------------------------------------------------------ internals

    def _create_or_merge(
        self, candidate: Alert, existing: Alert | None, details: dict[str, Any]
    ) -> AlertOutcome:
        if existing is None:
            with db_transaction(self.conn):
                self._save_history_audit(
                    candidate, "created", SYSTEM_ACTOR, SYSTEM_ACTOR, details, new=True
                )
            notes = self._notify(candidate, NotificationTrigger.CREATED)
            return AlertOutcome(AlertAction.CREATED, candidate, "New alert created.", notes)

        alert = existing
        alert.occurrence_count += 1
        alert.last_seen_at = max(ensure_utc(alert.last_seen_at), ensure_utc(candidate.last_seen_at))
        alert.updated_at = datetime.now(UTC)
        merged = alert.evidence_refs + [
            r for r in candidate.evidence_refs if r not in alert.evidence_refs
        ]
        alert.evidence_refs = merged[-self.policy.max_evidence_refs :]

        if candidate.priority.rank > alert.priority.rank:
            action, trigger = AlertAction.UPGRADED, NotificationTrigger.UPGRADED
            reason = f"Severity rose from {alert.priority.value} to {candidate.priority.value}."
            self._adopt(alert, candidate)
            if alert.status == AlertStatus.ACKNOWLEDGED:
                alert.status = AlertStatus.OPEN  # higher severity needs fresh attention
        elif candidate.confidence >= alert.confidence + self.policy.material_confidence_delta:
            action, trigger = AlertAction.EVIDENCE_UPDATED, NotificationTrigger.EVIDENCE_UPDATED
            reason = f"Confidence rose from {alert.confidence:.2f} to {candidate.confidence:.2f}."
            self._adopt(alert, candidate, keep_priority=True)
        else:
            action, trigger = AlertAction.DUPLICATE_SUPPRESSED, None
            reason = "Same ongoing situation without material change; notification suppressed."

        with db_transaction(self.conn):
            self._save_history_audit(
                alert, action.value, SYSTEM_ACTOR, SYSTEM_ACTOR, {**details, "reason": reason}
            )
        notes = self._notify(alert, trigger) if trigger else []
        return AlertOutcome(action, alert, reason, notes)

    @staticmethod
    def _adopt(alert: Alert, candidate: Alert, keep_priority: bool = False) -> None:
        if not keep_priority:
            alert.priority = candidate.priority
            alert.recommended_action = candidate.recommended_action
        for name in (
            "classification",
            "classification_id",
            "activity_event_id",
            "confidence",
            "title",
            "description",
            "reason",
            "telemetry_snapshot",
        ):
            setattr(alert, name, getattr(candidate, name))

    def _escalate(
        self, alert: Alert, actor_name: str, actor_id: str, reason: str, now: datetime | None = None
    ) -> Alert:
        alert.escalation_level += 1
        alert.status = AlertStatus.ESCALATED
        alert.escalated_at = now or datetime.now(UTC)
        alert.updated_at = alert.escalated_at
        with db_transaction(self.conn):
            self._save_history_audit(
                alert,
                "escalated",
                actor_name,
                actor_id,
                {"reason": reason, "level": alert.escalation_level},
            )
        self._notify(alert, NotificationTrigger.ESCALATED)
        return alert

    def _notify(self, alert: Alert, trigger: NotificationTrigger) -> list[Notification]:
        """Deliver after the alert is committed, so slow channels never hold DB locks."""
        notes = self.dispatcher.notify(alert, trigger)
        self.conn.commit()
        return notes

    def _get_for_action(
        self, actor: TokenPayload, property_id: UUID, alert_id: UUID, roles: set[Role]
    ) -> Alert:
        authorize_property_access(actor, property_id, roles)
        alert = self.alerts.get_alert(property_id, alert_id)
        if alert is None:
            raise AlertError(f"Alert {alert_id} not found for property {property_id}.")
        return alert

    @staticmethod
    def _require_active(alert: Alert) -> None:
        if not alert.status.is_active:
            raise AlertError(f"Alert is already closed ({alert.status.value}).")

    def _save_with_history(
        self, alert: Alert, action: str, actor: TokenPayload, details: dict[str, Any]
    ) -> Alert:
        alert.updated_at = datetime.now(UTC)
        with db_transaction(self.conn):
            self._save_history_audit(alert, action, actor.username, actor.sub, details)
        return alert

    def _save_history_audit(
        self,
        alert: Alert,
        action: str,
        actor_name: str,
        actor_id: str,
        details: dict[str, Any],
        new: bool = False,
    ) -> None:
        if new:
            self.alerts.create_alert(alert)
        else:
            self.alerts.save_alert(alert)
        self.alerts.add_event(
            AlertEvent(
                alert_id=alert.id,
                property_id=alert.property_id,
                action=action,
                actor=actor_name,
                details=details,
            )
        )
        self.audit.log(
            AuditRecord(
                actor_id=actor_id,
                action=f"alert.{action}",
                resource_type="alert",
                resource_id=str(alert.id),
                property_id=str(alert.property_id),
                details={k: str(v) for k, v in details.items() if v is not None},
            )
        )

    def _telemetry_snapshot(self, event: ActivityEvent) -> dict[str, Any]:
        """Flight-controller telemetry closest to (at or before) the event start."""
        if event.mission_id is None:
            return {}
        mission = self.drones.get_mission(event.property_id, event.mission_id)
        if mission is None:
            return {}
        sample = self.drones.get_telemetry_at(mission.drone_id, event.start_time)
        return self._snapshot_from_sample(sample) if sample else {}

    @staticmethod
    def _snapshot_from_sample(sample: TelemetrySample) -> dict[str, Any]:
        return {
            "source": "flight_controller",
            "time": ensure_utc(sample.time).isoformat(),
            "drone_id": str(sample.drone_id),
            "mission_id": str(sample.mission_id) if sample.mission_id else None,
            "lat": sample.lat,
            "lon": sample.lon,
            "altitude_m": sample.altitude_m,
            "heading_deg": sample.heading_deg,
            "battery_pct": sample.battery_pct,
            "connectivity_ok": sample.connectivity_ok,
            "gps_fix": sample.gps_fix,
            "camera_ok": sample.camera_ok,
            "warnings": sample.warnings,
        }
