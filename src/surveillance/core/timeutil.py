"""Timezone helpers.

All timestamps are stored as UTC ISO-8601 strings so that SQL string comparison matches
chronological order. Property-local time is only used for human-facing rules such as
quiet hours and for hour-of-day baselines.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def ensure_utc(dt: datetime) -> datetime:
    """Return dt as an aware UTC datetime. Naive datetimes are assumed to already be UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def utc_iso(dt: datetime) -> str:
    """Serialize a datetime as a UTC ISO-8601 string for storage."""
    return ensure_utc(dt).isoformat()


def utc_iso_or_none(dt: datetime | None) -> str | None:
    """Serialize an optional datetime as a UTC ISO-8601 string."""
    return utc_iso(dt) if dt is not None else None


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 string (with or without offset) into an aware UTC datetime."""
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO-8601 timestamp '{value}'. Expected e.g. 2026-12-18T10:00:00+00:00."
        ) from exc
    return ensure_utc(parsed)


def get_zone_info(tz_name: str) -> ZoneInfo:
    """Resolve an IANA timezone name, raising ValueError for unknown names."""
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown timezone '{tz_name}'.") from exc


def to_local(dt: datetime, tz_name: str) -> datetime:
    """Convert a datetime to the given property timezone."""
    return ensure_utc(dt).astimezone(get_zone_info(tz_name))
