"""Alert notification channels (in-app, webhook, email) and preference-based routing."""

from surveillance.notifications.channels import (
    ChannelError,
    EmailChannel,
    InAppChannel,
    NotificationChannel,
    NotificationMessage,
    WebhookChannel,
    channels_from_settings,
)
from surveillance.notifications.dispatcher import NotificationDispatcher

__all__ = [
    "ChannelError",
    "EmailChannel",
    "InAppChannel",
    "NotificationChannel",
    "NotificationDispatcher",
    "NotificationMessage",
    "WebhookChannel",
    "channels_from_settings",
]
