"""One shared way to turn period/date arguments into a property-local TimeRange."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from surveillance.core.timeranges import Period, TimeRange, TimeRangeResolver
from surveillance.db.repositories.property_repo import PropertyRepository


def resolver_for(props: PropertyRepository, property_id: UUID) -> TimeRangeResolver:
    prop = props.get_property(property_id)
    if prop is None:
        raise ValueError(f"Property {property_id} not found.")
    return TimeRangeResolver(prop.timezone)


def parse_period(value: str) -> Period:
    wanted = value.strip().lower()
    for p in Period:
        if p.value == wanted:
            return p
    raise ValueError(f"Invalid period '{value}'. Allowed: {', '.join(p.value for p in Period)}.")


def range_for(
    resolver: TimeRangeResolver,
    now: datetime,
    period: str | None = None,
    on: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> TimeRange:
    """``period`` (+ ``on``), a date ``on`` alone, or explicit ``start`` and ``end``."""
    if on and not period:
        period = Period.DATE.value
    if period:
        return resolver.resolve(parse_period(period), now, on, start, end)
    if start and end:
        return resolver.resolve(Period.CUSTOM, now, start=start, end=end)
    allowed = ", ".join(p.value for p in Period)
    raise ValueError(f"A time range is required: give period ({allowed}) or both start and end.")
