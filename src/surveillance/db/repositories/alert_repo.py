"""Alert, alert-history, notification, and notification-preference repositories."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from surveillance.core.timeutil import utc_iso, utc_iso_or_none
from surveillance.schemas.alerts import (
    ACTIVE_ALERT_STATUSES,
    Alert,
    AlertEvent,
    AlertPriority,
    AlertSource,
    AlertStatus,
    Notification,
    NotificationChannelType,
    NotificationPreference,
    NotificationTrigger,
)
from surveillance.schemas.vision import ClassificationLabel

_ALERT_COLUMNS = (
    "id, property_id, source, zone_id, classification_id, activity_event_id, drone_id, "
    "mission_id, dedup_key, classification, priority, status, confidence, title, description, "
    "reason, recommended_action, evidence_refs, telemetry_snapshot, occurrence_count, "
    "escalation_level, acknowledged_by, resolved_by, resolution_note, created_at, updated_at, "
    "last_seen_at, escalated_at, resolved_at"
)


def _uuid(value: str | None) -> UUID | None:
    return UUID(value) if value else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _str(value: object | None) -> str | None:
    return str(value) if value is not None else None


class AlertRepository:
    """Data access for prioritized alerts, their history, and duplicate lookup."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _to_alert(row: sqlite3.Row) -> Alert:
        return Alert(
            id=UUID(row["id"]),
            property_id=UUID(row["property_id"]),
            source=AlertSource(row["source"]),
            zone_id=_uuid(row["zone_id"]),
            classification_id=_uuid(row["classification_id"]),
            activity_event_id=_uuid(row["activity_event_id"]),
            drone_id=_uuid(row["drone_id"]),
            mission_id=_uuid(row["mission_id"]),
            dedup_key=row["dedup_key"],
            classification=(
                ClassificationLabel(row["classification"]) if row["classification"] else None
            ),
            priority=AlertPriority(row["priority"]),
            status=AlertStatus(row["status"]),
            confidence=row["confidence"],
            title=row["title"],
            description=row["description"],
            reason=row["reason"],
            recommended_action=row["recommended_action"],
            evidence_refs=json.loads(row["evidence_refs"]),
            telemetry_snapshot=json.loads(row["telemetry_snapshot"]),
            occurrence_count=row["occurrence_count"],
            escalation_level=row["escalation_level"],
            acknowledged_by=row["acknowledged_by"],
            resolved_by=row["resolved_by"],
            resolution_note=row["resolution_note"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            last_seen_at=datetime.fromisoformat(row["last_seen_at"]),
            escalated_at=_dt(row["escalated_at"]),
            resolved_at=_dt(row["resolved_at"]),
        )

    @staticmethod
    def _alert_values(a: Alert) -> tuple[Any, ...]:
        return (
            str(a.id),
            str(a.property_id),
            a.source.value,
            _str(a.zone_id),
            _str(a.classification_id),
            _str(a.activity_event_id),
            _str(a.drone_id),
            _str(a.mission_id),
            a.dedup_key,
            a.classification.value if a.classification else None,
            a.priority.value,
            a.status.value,
            a.confidence,
            a.title,
            a.description,
            a.reason,
            a.recommended_action,
            json.dumps(a.evidence_refs),
            json.dumps(a.telemetry_snapshot, default=str),
            a.occurrence_count,
            a.escalation_level,
            a.acknowledged_by,
            a.resolved_by,
            a.resolution_note,
            utc_iso(a.created_at),
            utc_iso(a.updated_at),
            utc_iso(a.last_seen_at),
            utc_iso_or_none(a.escalated_at),
            utc_iso_or_none(a.resolved_at),
        )

    # ------------------------------------------------------------------ alerts

    def create_alert(self, alert: Alert) -> Alert:
        placeholders = ", ".join("?" for _ in _ALERT_COLUMNS.split(","))
        self.conn.execute(
            f"INSERT INTO alerts ({_ALERT_COLUMNS}) VALUES ({placeholders})",
            self._alert_values(alert),
        )
        return alert

    def save_alert(self, alert: Alert) -> Alert:
        """Persist every mutable field of an existing alert."""
        columns = [c.strip() for c in _ALERT_COLUMNS.split(",")]
        values = self._alert_values(alert)
        assignments = ", ".join(f"{c} = ?" for c in columns[1:])
        self.conn.execute(
            f"UPDATE alerts SET {assignments} WHERE id = ? AND property_id = ?",
            (*values[1:], str(alert.id), str(alert.property_id)),
        )
        return alert

    def get_alert(self, property_id: UUID | str, alert_id: UUID | str) -> Alert | None:
        row = self.conn.execute(
            "SELECT * FROM alerts WHERE id = ? AND property_id = ?",
            (str(alert_id), str(property_id)),
        ).fetchone()
        return self._to_alert(row) if row else None

    def find_active_by_dedup_key(
        self,
        property_id: UUID | str,
        dedup_key: str,
        seen_since: datetime | None = None,
        created_before: datetime | None = None,
    ) -> Alert | None:
        """Most recent active alert with this key whose observation span overlaps the window.

        ``seen_since`` / ``created_before`` bound the window on both sides so out-of-order
        processing (e.g. a backlog of recorded video) never merges with a later situation.
        """
        placeholders = ",".join("?" for _ in ACTIVE_ALERT_STATUSES)
        sql = (
            f"SELECT * FROM alerts WHERE property_id = ? AND dedup_key = ? "
            f"AND status IN ({placeholders})"
        )
        params: list[str] = [str(property_id), dedup_key, *[s.value for s in ACTIVE_ALERT_STATUSES]]
        if seen_since is not None:
            sql += " AND last_seen_at >= ?"
            params.append(utc_iso(seen_since))
        if created_before is not None:
            sql += " AND created_at <= ?"
            params.append(utc_iso(created_before))
        sql += " ORDER BY last_seen_at DESC LIMIT 1"
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return self._to_alert(row) if row else None

    def list_alerts(
        self,
        property_id: UUID | str,
        priority: AlertPriority | None = None,
        status: AlertStatus | None = None,
        zone_id: UUID | str | None = None,
        active_only: bool = False,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 200,
    ) -> list[Alert]:
        """Alerts for a property, newest first. ``since``/``until`` bound ``created_at``
        as a half-open range ``[since, until)``."""
        sql = "SELECT * FROM alerts WHERE property_id = ?"
        params: list[str | int] = [str(property_id)]
        if priority:
            sql += " AND priority = ?"
            params.append(priority.value)
        if status:
            sql += " AND status = ?"
            params.append(status.value)
        if active_only:
            sql += f" AND status IN ({','.join('?' for _ in ACTIVE_ALERT_STATUSES)})"
            params.extend(s.value for s in ACTIVE_ALERT_STATUSES)
        if zone_id:
            sql += " AND zone_id = ?"
            params.append(str(zone_id))
        if since:
            sql += " AND created_at >= ?"
            params.append(utc_iso(since))
        if until:
            sql += " AND created_at < ?"
            params.append(utc_iso(until))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [self._to_alert(r) for r in rows]

    def count_alerts(
        self,
        property_id: UUID | str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[tuple[AlertPriority, AlertStatus, AlertSource, int]]:
        """Exact alert counts per (priority, current status, source), created in [since, until)."""
        sql = "SELECT priority, status, source, COUNT(*) AS n FROM alerts WHERE property_id = ?"
        params: list[str] = [str(property_id)]
        if since:
            sql += " AND created_at >= ?"
            params.append(utc_iso(since))
        if until:
            sql += " AND created_at < ?"
            params.append(utc_iso(until))
        sql += " GROUP BY priority, status, source"
        return [
            (
                AlertPriority(r["priority"]),
                AlertStatus(r["status"]),
                AlertSource(r["source"]),
                r["n"],
            )
            for r in self.conn.execute(sql, tuple(params)).fetchall()
        ]

    def list_escalation_candidates(
        self, priority: AlertPriority, older_than: datetime
    ) -> list[Alert]:
        """Unacknowledged alerts of a priority whose last escalation step is older than a time."""
        rows = self.conn.execute(
            """
            SELECT * FROM alerts
            WHERE priority = ? AND status IN ('open', 'escalated')
              AND COALESCE(escalated_at, created_at) <= ?
            ORDER BY created_at
            """,
            (priority.value, utc_iso(older_than)),
        ).fetchall()
        return [self._to_alert(r) for r in rows]

    def count_active_by_priority(self, property_id: UUID | str) -> dict[str, int]:
        placeholders = ",".join("?" for _ in ACTIVE_ALERT_STATUSES)
        rows = self.conn.execute(
            f"""
            SELECT priority, COUNT(*) AS n FROM alerts
            WHERE property_id = ? AND status IN ({placeholders})
            GROUP BY priority
            """,
            (str(property_id), *[s.value for s in ACTIVE_ALERT_STATUSES]),
        ).fetchall()
        counts = {p.value: 0 for p in AlertPriority}
        counts.update({r["priority"]: r["n"] for r in rows})
        return counts

    def update_status(
        self,
        property_id: UUID | str,
        alert_id: UUID | str,
        status: AlertStatus,
        actor_username: str | None = None,
    ) -> Alert | None:
        """Minimal status change (kept for simple callers; AlertService adds history/rules)."""
        alert = self.get_alert(property_id, alert_id)
        if alert is None:
            return None
        now = datetime.now(UTC)
        alert.status = status
        alert.updated_at = now
        if status == AlertStatus.ACKNOWLEDGED and actor_username:
            alert.acknowledged_by = actor_username
        if status in (AlertStatus.RESOLVED, AlertStatus.SUPPRESSED):
            alert.resolved_at = now
            alert.resolved_by = actor_username
        return self.save_alert(alert)

    # ------------------------------------------------------------------ history

    def add_event(self, event: AlertEvent) -> AlertEvent:
        self.conn.execute(
            """
            INSERT INTO alert_events (id, alert_id, property_id, time, action, actor, details)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(event.id),
                str(event.alert_id),
                str(event.property_id),
                utc_iso(event.time),
                event.action,
                event.actor,
                json.dumps(event.details, default=str),
            ),
        )
        return event

    def list_events(self, property_id: UUID | str, alert_id: UUID | str) -> list[AlertEvent]:
        rows = self.conn.execute(
            "SELECT * FROM alert_events WHERE alert_id = ? AND property_id = ? "
            "ORDER BY time, rowid",
            (str(alert_id), str(property_id)),
        ).fetchall()
        return [
            AlertEvent(
                id=UUID(r["id"]),
                alert_id=UUID(r["alert_id"]),
                property_id=UUID(r["property_id"]),
                time=datetime.fromisoformat(r["time"]),
                action=r["action"],
                actor=r["actor"],
                details=json.loads(r["details"]),
            )
            for r in rows
        ]


class NotificationRepository:
    """Notification delivery log (the in-app inbox) and user notification preferences."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ preferences

    @staticmethod
    def _to_pref(r: sqlite3.Row) -> NotificationPreference:
        return NotificationPreference(
            id=UUID(r["id"]),
            user_id=UUID(r["user_id"]),
            property_id=_uuid(r["property_id"]),
            channel=NotificationChannelType(r["channel"]),
            target=r["target"],
            min_priority=AlertPriority(r["min_priority"]),
            notify_on_escalation=bool(r["notify_on_escalation"]),
            enabled=bool(r["enabled"]),
            created_at=datetime.fromisoformat(r["created_at"]),
        )

    def list_preferences(self, user_id: UUID | str) -> list[NotificationPreference]:
        rows = self.conn.execute(
            "SELECT * FROM notification_preferences WHERE user_id = ? ORDER BY created_at",
            (str(user_id),),
        ).fetchall()
        return [self._to_pref(r) for r in rows]

    def replace_preferences(
        self, user_id: UUID | str, prefs: list[NotificationPreference]
    ) -> list[NotificationPreference]:
        """Replace all of a user's preferences (the caller wraps this in a transaction)."""
        self.conn.execute("DELETE FROM notification_preferences WHERE user_id = ?", (str(user_id),))
        for p in prefs:
            self.conn.execute(
                """
                INSERT INTO notification_preferences (
                    id, user_id, property_id, channel, target, min_priority,
                    notify_on_escalation, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(p.id),
                    str(user_id),
                    _str(p.property_id),
                    p.channel.value,
                    p.target,
                    p.min_priority.value,
                    int(p.notify_on_escalation),
                    int(p.enabled),
                    utc_iso(p.created_at),
                ),
            )
        return self.list_preferences(user_id)

    # ------------------------------------------------------------------ deliveries

    def add_notification(self, n: Notification) -> Notification:
        self.conn.execute(
            """
            INSERT INTO notifications (
                id, alert_id, property_id, user_id, channel, target, trigger, title, body,
                status, error, created_at, read_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(n.id),
                str(n.alert_id),
                str(n.property_id),
                str(n.user_id),
                n.channel.value,
                n.target,
                n.trigger.value,
                n.title,
                n.body,
                n.status,
                n.error,
                utc_iso(n.created_at),
                utc_iso_or_none(n.read_at),
            ),
        )
        return n

    @staticmethod
    def _to_notification(r: sqlite3.Row) -> Notification:
        return Notification(
            id=UUID(r["id"]),
            alert_id=UUID(r["alert_id"]),
            property_id=UUID(r["property_id"]),
            user_id=UUID(r["user_id"]),
            channel=NotificationChannelType(r["channel"]),
            target=r["target"],
            trigger=NotificationTrigger(r["trigger"]),
            title=r["title"],
            body=r["body"],
            status=r["status"],
            error=r["error"],
            created_at=datetime.fromisoformat(r["created_at"]),
            read_at=_dt(r["read_at"]),
        )

    def list_for_user(
        self,
        user_id: UUID | str,
        unread_only: bool = False,
        channel: NotificationChannelType | None = None,
        limit: int = 100,
    ) -> list[Notification]:
        sql = "SELECT * FROM notifications WHERE user_id = ?"
        params: list[str | int] = [str(user_id)]
        if unread_only:
            sql += " AND read_at IS NULL"
        if channel:
            sql += " AND channel = ?"
            params.append(channel.value)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        return [self._to_notification(r) for r in self.conn.execute(sql, tuple(params))]

    def list_for_alert(self, alert_id: UUID | str) -> list[Notification]:
        rows = self.conn.execute(
            "SELECT * FROM notifications WHERE alert_id = ? ORDER BY created_at, rowid",
            (str(alert_id),),
        ).fetchall()
        return [self._to_notification(r) for r in rows]

    def mark_read(self, user_id: UUID | str, notification_id: UUID | str) -> bool:
        cur = self.conn.execute(
            "UPDATE notifications SET read_at = ? WHERE id = ? AND user_id = ? AND read_at IS NULL",
            (utc_iso(datetime.now(UTC)), str(notification_id), str(user_id)),
        )
        return cur.rowcount > 0
