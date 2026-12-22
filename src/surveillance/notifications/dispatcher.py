"""Routes alert notifications to users according to their preferences.

Recipients are active users with access to the alert's property (admins included).
Users without any preference get an in-app notification for every alert, so nobody with
access silently misses alerts. Every delivery attempt is stored, including failures.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping

from surveillance.db.repositories.alert_repo import NotificationRepository
from surveillance.db.repositories.audit_repo import UserRepository
from surveillance.notifications.channels import (
    NotificationChannel,
    NotificationMessage,
)
from surveillance.schemas.alerts import (
    Alert,
    AlertPriority,
    Notification,
    NotificationChannelType,
    NotificationPreference,
    NotificationTrigger,
    UserAccount,
)

logger = logging.getLogger(__name__)

_TRIGGER_TEXT = {
    NotificationTrigger.CREATED: "New alert",
    NotificationTrigger.UPGRADED: "Alert severity increased",
    NotificationTrigger.EVIDENCE_UPDATED: "New evidence on alert",
    NotificationTrigger.ESCALATED: "Alert escalated",
}


class NotificationDispatcher:
    def __init__(
        self,
        conn: sqlite3.Connection,
        channels: Mapping[NotificationChannelType, NotificationChannel],
        dashboard_base_url: str | None = None,
    ) -> None:
        self.users = UserRepository(conn)
        self.repo = NotificationRepository(conn)
        self.channels = dict(channels)
        self.dashboard_base_url = dashboard_base_url

    def validate_preference(self, pref: NotificationPreference) -> None:
        """Reject preferences whose channel is unavailable or whose target is invalid."""
        channel = self.channels.get(pref.channel)
        if channel is None:
            raise ValueError(f"Notification channel '{pref.channel.value}' is not configured.")
        channel.validate_target(pref.target)

    def notify(self, alert: Alert, trigger: NotificationTrigger) -> list[Notification]:
        """Deliver to every matching (user, preference). Never raises on delivery failure."""
        message = self._message(alert, trigger)
        delivered: list[Notification] = []
        for user in self.users.list_users_with_access(alert.property_id):
            for pref in self._preferences_for(user, alert):
                if not self._wants(pref, alert.priority, trigger):
                    continue
                delivered.append(self._deliver(user, pref, alert, trigger, message))
        return delivered

    # ------------------------------------------------------------------ helpers

    def _preferences_for(self, user: UserAccount, alert: Alert) -> list[NotificationPreference]:
        prefs = [
            p
            for p in self.repo.list_preferences(user.id)
            if p.enabled and p.property_id in (None, alert.property_id)
        ]
        if prefs:
            return prefs
        return [NotificationPreference(user_id=user.id, channel=NotificationChannelType.IN_APP)]

    @staticmethod
    def _wants(
        pref: NotificationPreference, priority: AlertPriority, trigger: NotificationTrigger
    ) -> bool:
        if trigger == NotificationTrigger.ESCALATED and pref.notify_on_escalation:
            return True
        return priority.rank >= pref.min_priority.rank

    def _deliver(
        self,
        user: UserAccount,
        pref: NotificationPreference,
        alert: Alert,
        trigger: NotificationTrigger,
        message: NotificationMessage,
    ) -> Notification:
        status, error = "sent", None
        channel = self.channels.get(pref.channel)
        try:
            if channel is None:
                raise RuntimeError(f"Channel '{pref.channel.value}' is not configured.")
            channel.send(message, pref.target)
        except Exception as exc:  # one failing channel must not block other recipients
            status, error = "failed", str(exc)
            logger.warning("Notification to %s via %s failed: %s", user.username, pref.channel, exc)
        return self.repo.add_notification(
            Notification(
                alert_id=alert.id,
                property_id=alert.property_id,
                user_id=user.id,
                channel=pref.channel,
                target=pref.target,
                trigger=trigger,
                title=message.title,
                body=message.body,
                status=status,
                error=error,
            )
        )

    def _message(self, alert: Alert, trigger: NotificationTrigger) -> NotificationMessage:
        link = (
            f"{self.dashboard_base_url.rstrip('/')}/?alert={alert.id}"
            if self.dashboard_base_url
            else None
        )
        body = (
            f"{_TRIGGER_TEXT[trigger]} [{alert.priority.value}]: {alert.description}\n"
            f"Reason: {alert.reason}\n"
            f"Recommended action: {alert.recommended_action}"
        )
        return NotificationMessage(
            alert_id=str(alert.id),
            property_id=str(alert.property_id),
            priority=alert.priority.value,
            trigger=trigger.value,
            title=f"{_TRIGGER_TEXT[trigger]}: {alert.title}",
            body=body,
            link=link,
        )
