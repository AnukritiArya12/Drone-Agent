"""Resolve human time expressions ("today", "last week") into exact UTC ranges.

Ranges are half-open ``[start, end)`` and computed in the property's local timezone, so
"today" means local midnight to local midnight, including days that are 23 or 25 hours long
because of daylight-saving changes. Language models must never do this arithmetic themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from surveillance.core.timeutil import ensure_utc, get_zone_info


class Period(StrEnum):
    TODAY = "today"
    YESTERDAY = "yesterday"
    THIS_WEEK = "this_week"
    LAST_WEEK = "last_week"
    THIS_MONTH = "this_month"
    LAST_MONTH = "last_month"
    LAST_24H = "last_24h"
    LAST_7D = "last_7d"
    LAST_30D = "last_30d"
    DATE = "date"  # one local calendar day: needs ``on``
    CUSTOM = "custom"  # needs ``start`` and ``end``


_CALENDAR_DAY = {Period.TODAY, Period.YESTERDAY, Period.DATE}
_ROLLING = {Period.LAST_24H: 1, Period.LAST_7D: 7, Period.LAST_30D: 30}


@dataclass(frozen=True)
class TimeRange:
    start: datetime  # UTC, inclusive
    end: datetime  # UTC, exclusive
    timezone: str
    period: Period
    label: str

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("Time range end must be after its start.")

    def contains(self, moment: datetime) -> bool:
        return self.start <= ensure_utc(moment) < self.end

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        tz = get_zone_info(self.timezone)
        current = ensure_utc(now or datetime.now(UTC))
        return {
            "period": self.period.value,
            "label": self.label,
            "timezone": self.timezone,
            "start_local": self.start.astimezone(tz).isoformat(),
            "end_local": self.end.astimezone(tz).isoformat(),
            "start_iso": self.start.isoformat(),
            "end_iso": self.end.isoformat(),
            "end_is_exclusive": True,
            "hours": round((self.end - self.start).total_seconds() / 3600, 2),
            "in_progress": self.start <= current < self.end,
        }


class TimeRangeResolver:
    """Turns periods into ranges for one property timezone. Weeks start on Monday."""

    def __init__(self, timezone: str, week_start: int = 0) -> None:
        self.timezone = timezone
        self.tz = get_zone_info(timezone)
        self.week_start = week_start

    def now_local(self, now: datetime | None = None) -> datetime:
        return ensure_utc(now or datetime.now(UTC)).astimezone(self.tz)

    def resolve(
        self,
        period: Period | str,
        now: datetime | None = None,
        on: str | date | None = None,
        start: str | datetime | None = None,
        end: str | datetime | None = None,
    ) -> TimeRange:
        """``on``: a local date (YYYY-MM-DD) for ``date``. ``start``/``end`` for ``custom``:
        a date (whole local day; ``end`` date inclusive) or a datetime (naive = local time)."""
        period = Period(period)
        current = ensure_utc(now or datetime.now(UTC))
        today = self.now_local(current).date()

        if period in _ROLLING:
            days = _ROLLING[period]
            until = current.replace(microsecond=0)
            label = "last 24 hours" if days == 1 else f"last {days} days"
            return TimeRange(until - timedelta(days=days), until, self.timezone, period, label)
        if period == Period.TODAY:
            return self._days(today, 1, period, f"today ({today.isoformat()})")
        if period == Period.YESTERDAY:
            day = today - timedelta(days=1)
            return self._days(day, 1, period, f"yesterday ({day.isoformat()})")
        if period == Period.DATE:
            if on is None:
                raise ValueError("Period 'date' needs a local date, e.g. on='2026-12-17'.")
            day = _as_date(on)
            return self._days(day, 1, period, day.isoformat())
        if period in (Period.THIS_WEEK, Period.LAST_WEEK):
            monday = today - timedelta(days=(today.weekday() - self.week_start) % 7)
            if period == Period.LAST_WEEK:
                monday -= timedelta(days=7)
            last = monday + timedelta(days=6)
            return self._days(monday, 7, period, f"week {monday.isoformat()} to {last.isoformat()}")
        if period in (Period.THIS_MONTH, Period.LAST_MONTH):
            first = today.replace(day=1)
            if period == Period.LAST_MONTH:
                first = (first - timedelta(days=1)).replace(day=1)
            return self._span(first, _next_month(first), period, f"{first:%B %Y}")
        # CUSTOM
        if start is None or end is None:
            raise ValueError("Period 'custom' needs both start and end.")
        begin_utc = self.boundary(start, is_end=False)
        end_utc = self.boundary(end, is_end=True)
        if end_utc <= begin_utc:
            raise ValueError("Custom range end must be after its start.")
        return TimeRange(begin_utc, end_utc, self.timezone, period, f"{start} to {end}")

    def previous(self, rng: TimeRange) -> TimeRange:
        """The period immediately before ``rng``, of the same kind, for comparisons."""
        local_start = rng.start.astimezone(self.tz).date()
        if rng.period in _CALENDAR_DAY:
            day = local_start - timedelta(days=1)
            return self._days(day, 1, Period.DATE, day.isoformat())
        if rng.period in (Period.THIS_WEEK, Period.LAST_WEEK):
            monday = local_start - timedelta(days=7)
            last = monday + timedelta(days=6)
            label = f"week {monday.isoformat()} to {last.isoformat()}"
            return self._days(monday, 7, Period.LAST_WEEK, label)
        if rng.period in (Period.THIS_MONTH, Period.LAST_MONTH):
            first = (local_start - timedelta(days=1)).replace(day=1)
            return self._span(first, local_start, Period.LAST_MONTH, f"{first:%B %Y}")
        length = rng.end - rng.start
        return TimeRange(
            rng.start - length, rng.start, self.timezone, Period.CUSTOM, f"preceding {length}"
        )

    # ------------------------------------------------------------------ helpers

    def _midnight(self, day: date) -> datetime:
        return datetime.combine(day, time(0), tzinfo=self.tz).astimezone(UTC)

    def _days(self, first: date, days: int, period: Period, label: str) -> TimeRange:
        return self._span(first, first + timedelta(days=days), period, label)

    def _span(self, first: date, end_day: date, period: Period, label: str) -> TimeRange:
        return TimeRange(
            self._midnight(first), self._midnight(end_day), self.timezone, period, label
        )

    def boundary(self, value: str | datetime, is_end: bool) -> datetime:
        """One range bound in UTC. A date means local midnight (the next one if ``is_end``,
        so end dates are inclusive); a datetime without an offset is property local time."""
        if isinstance(value, str) and len(value.strip()) == 10:
            day = _as_date(value)
            return self._midnight(day + timedelta(days=1) if is_end else day)
        moment = value if isinstance(value, datetime) else _parse_datetime(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.tz)
        return moment.astimezone(UTC)


def _as_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}'. Expected YYYY-MM-DD.") from exc


def _parse_datetime(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid date/time '{value}'. Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM; "
            "for words like 'yesterday' use the period argument instead."
        ) from exc


def _next_month(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1)
