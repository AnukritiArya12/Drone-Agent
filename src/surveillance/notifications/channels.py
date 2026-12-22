"""Notification delivery channels.

Each channel delivers one ``NotificationMessage`` to one target and raises on failure. The
dispatcher records every attempt (success or failure) so nothing is silently lost.
Messages carry alert metadata and a dashboard link only, never media, so evidence stays
behind access control.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import smtplib
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from urllib.parse import urlparse

from surveillance.config import Settings
from surveillance.schemas.alerts import NotificationChannelType

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NotificationMessage:
    alert_id: str
    property_id: str
    priority: str
    trigger: str
    title: str
    body: str
    link: str | None = None


class ChannelError(RuntimeError):
    """Raised when a channel cannot deliver a message."""


class NotificationChannel(ABC):
    channel_type: NotificationChannelType

    @abstractmethod
    def send(self, message: NotificationMessage, target: str | None) -> None:
        """Deliver the message or raise ``ChannelError``."""

    def validate_target(self, target: str | None) -> None:  # noqa: B027 - optional hook
        """Raise ValueError if ``target`` is not acceptable. Default: any target is fine."""


class InAppChannel(NotificationChannel):
    """The notifications table itself is the in-app inbox, so sending is a no-op."""

    channel_type = NotificationChannelType.IN_APP

    def send(self, message: NotificationMessage, target: str | None) -> None:
        return None


class WebhookChannel(NotificationChannel):
    """HTTP POST of a JSON payload, signed with HMAC-SHA256 when a secret is configured.

    Receivers verify ``X-Surveillance-Signature: sha256=<hex>`` over the raw request body.
    Only https URLs are accepted unless ``allow_http`` is set (local testing).
    """

    channel_type = NotificationChannelType.WEBHOOK

    def __init__(
        self,
        signing_secret: str = "",
        timeout_sec: float = 5.0,
        allow_http: bool = False,
        opener: Callable[..., object] | None = None,
    ) -> None:
        self.signing_secret = signing_secret
        self.timeout_sec = timeout_sec
        self.allow_http = allow_http
        self._open = opener or urllib.request.urlopen

    def validate_target(self, target: str | None) -> None:
        if not target:
            raise ValueError("A webhook preference needs a target URL.")
        parsed = urlparse(target)
        allowed = {"https", "http"} if self.allow_http else {"https"}
        if parsed.scheme not in allowed or not parsed.netloc:
            raise ValueError(f"Webhook URL must use {' or '.join(sorted(allowed))}: '{target}'.")

    def send(self, message: NotificationMessage, target: str | None) -> None:
        self.validate_target(target)
        body = json.dumps(asdict(message)).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "surveillance-alerts/1"}
        if self.signing_secret:
            digest = hmac.new(self.signing_secret.encode(), body, hashlib.sha256).hexdigest()
            headers["X-Surveillance-Signature"] = f"sha256={digest}"
        request = urllib.request.Request(str(target), data=body, headers=headers, method="POST")
        try:
            response = self._open(request, timeout=self.timeout_sec)
            status = getattr(response, "status", 200)
            if hasattr(response, "close"):
                response.close()
        except Exception as exc:  # network errors vary widely; all are delivery failures
            raise ChannelError(f"Webhook delivery failed: {exc}") from exc
        if not 200 <= int(status) < 300:
            raise ChannelError(f"Webhook returned HTTP {status}.")


class EmailChannel(NotificationChannel):
    """Plain-text email over SMTP (STARTTLS by default)."""

    channel_type = NotificationChannelType.EMAIL

    def __init__(
        self,
        host: str,
        port: int,
        sender: str,
        username: str = "",
        password: str = "",
        starttls: bool = True,
        smtp_factory: Callable[[str, int], smtplib.SMTP] | None = None,
    ) -> None:
        self.host, self.port, self.sender = host, port, sender
        self.username, self.password, self.starttls = username, password, starttls
        self._smtp_factory = smtp_factory or (lambda h, p: smtplib.SMTP(h, p, timeout=10))

    def validate_target(self, target: str | None) -> None:
        if not target or "@" not in target or any(c in target for c in "\r\n"):
            raise ValueError("An email preference needs a valid target address.")

    def send(self, message: NotificationMessage, target: str | None) -> None:
        self.validate_target(target)
        email = EmailMessage()
        email["Subject"] = f"[{message.priority}] {message.title}"
        email["From"] = self.sender
        email["To"] = str(target)
        link = f"\n\nOpen in dashboard: {message.link}" if message.link else ""
        email.set_content(f"{message.body}{link}")
        try:
            with self._smtp_factory(self.host, self.port) as smtp:
                if self.starttls:
                    smtp.starttls()
                if self.username:
                    smtp.login(self.username, self.password)
                smtp.send_message(email)
        except (OSError, smtplib.SMTPException) as exc:
            raise ChannelError(f"Email delivery failed: {exc}") from exc


def channels_from_settings(
    settings: Settings,
) -> dict[NotificationChannelType, NotificationChannel]:
    """Build the channels enabled by configuration. Email needs SMTP_HOST and SMTP_FROM."""
    channels: dict[NotificationChannelType, NotificationChannel] = {
        NotificationChannelType.IN_APP: InAppChannel(),
        NotificationChannelType.WEBHOOK: WebhookChannel(
            signing_secret=settings.webhook_signing_secret,
            timeout_sec=settings.webhook_timeout_sec,
            allow_http=settings.webhook_allow_http,
        ),
    }
    if settings.smtp_host and settings.smtp_from:
        channels[NotificationChannelType.EMAIL] = EmailChannel(
            host=settings.smtp_host,
            port=settings.smtp_port,
            sender=settings.smtp_from,
            username=settings.smtp_username,
            password=settings.smtp_password,
            starttls=settings.smtp_starttls,
        )
    return channels
