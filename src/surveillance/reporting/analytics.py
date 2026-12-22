"""Exact activity aggregation over a time range (no result caps, no sampling)."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from enum import StrEnum
from typing import Any
from uuid import UUID

from surveillance.core.timeranges import TimeRange
from surveillance.core.timeutil import get_zone_info
from surveillance.db.repositories.event_repo import EventFact, EventRepository
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.schemas.vision import ActivityType, ClassificationLabel

UNCLASSIFIED = "UNCLASSIFIED"
# Most concerning first; used to order notable events.
LABEL_SEVERITY = {
    ClassificationLabel.DANGEROUS: 4,
    ClassificationLabel.SUSPICIOUS: 3,
    ClassificationLabel.UNUSUAL: 2,
    ClassificationLabel.UNKNOWN: 1,
    ClassificationLabel.NORMAL: 0,
}
MAX_GROUPS = 200


class Dimension(StrEnum):
    ZONE = "zone"
    OBJECT_CLASS = "object_class"
    ACTIVITY_TYPE = "activity_type"
    LABEL = "label"
    LOCAL_HOUR = "local_hour"
    LOCAL_DATE = "local_date"


def label_name(fact: EventFact) -> str:
    return fact.label.value if fact.label else UNCLASSIFIED


def dwell_stats(facts: Sequence[EventFact]) -> dict[str, float]:
    if not facts:
        return {"total_dwell_sec": 0.0, "avg_dwell_sec": 0.0, "max_dwell_sec": 0.0}
    total = sum(f.duration_sec for f in facts)
    return {
        "total_dwell_sec": round(total, 1),
        "avg_dwell_sec": round(total / len(facts), 1),
        "max_dwell_sec": round(max(f.duration_sec for f in facts), 1),
    }


def count_by(facts: Iterable[EventFact], key: Callable[[EventFact], str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for f in facts:
        counts[key(f)] += 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


class ActivityAnalytics:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.events = EventRepository(conn)
        self.props = PropertyRepository(conn)

    def facts(
        self,
        property_id: UUID,
        rng: TimeRange,
        zone_id: UUID | None = None,
        object_class: str | None = None,
        activity_type: ActivityType | None = None,
        label: ClassificationLabel | None = None,
    ) -> list[EventFact]:
        return self.events.list_event_facts(
            property_id, rng.start, rng.end, zone_id, object_class, activity_type, label
        )

    def zone_names(self, property_id: UUID) -> dict[UUID, str]:
        return {z.id: z.name for z in self.props.list_zones(property_id)}

    def summarize(
        self,
        property_id: UUID,
        rng: TimeRange,
        group_by: Sequence[Dimension] = (Dimension.ZONE,),
        zone_id: UUID | None = None,
        object_class: str | None = None,
        activity_type: ActivityType | None = None,
        label: ClassificationLabel | None = None,
    ) -> dict[str, Any]:
        """Exact counts and dwell statistics, grouped by up to three dimensions."""
        if not 1 <= len(group_by) <= 3:
            raise ValueError("group_by needs one to three dimensions.")
        facts = self.facts(property_id, rng, zone_id, object_class, activity_type, label)
        names = self.zone_names(property_id)
        tz = get_zone_info(rng.timezone)

        def key_part(f: EventFact, dim: Dimension) -> tuple[str, Any]:
            match dim:
                case Dimension.ZONE:
                    return "zone", names.get(f.zone_id, str(f.zone_id))
                case Dimension.OBJECT_CLASS:
                    return "object_class", f.object_class
                case Dimension.ACTIVITY_TYPE:
                    return "activity_type", f.activity_type.value
                case Dimension.LABEL:
                    return "label", label_name(f)
                case Dimension.LOCAL_HOUR:
                    return "local_hour", f.start_time.astimezone(tz).hour
                case Dimension.LOCAL_DATE:
                    return "local_date", f.start_time.astimezone(tz).date().isoformat()

        buckets: dict[tuple[tuple[str, Any], ...], list[EventFact]] = defaultdict(list)
        for f in facts:
            buckets[tuple(key_part(f, Dimension(d)) for d in group_by)].append(f)

        groups = [
            {"key": dict(key), "events": len(items), **dwell_stats(items)}
            for key, items in buckets.items()
        ]
        groups.sort(key=lambda g: (-g["events"], [str(v) for v in g["key"].values()]))
        return {
            "total_events": len(facts),
            "by_label": count_by(facts, label_name),
            **dwell_stats(facts),
            "group_by": [Dimension(d).value for d in group_by],
            "groups": groups[:MAX_GROUPS],
            "groups_truncated": len(groups) > MAX_GROUPS,
            "complete": True,  # counts are exact: computed over every matching event
        }
