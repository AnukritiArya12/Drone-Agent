"""Deterministic property reports and period comparisons.

Every number is computed from stored records here, not by a language model. Agents and the
dashboard only present these results.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from surveillance.core.timeranges import TimeRange
from surveillance.core.timeutil import ensure_utc, get_zone_info
from surveillance.db.repositories.alert_repo import AlertRepository
from surveillance.db.repositories.drone_repo import DroneRepository
from surveillance.db.repositories.event_repo import EventFact
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.reporting.analytics import (
    LABEL_SEVERITY,
    UNCLASSIFIED,
    ActivityAnalytics,
    count_by,
    dwell_stats,
    label_name,
)
from surveillance.reporting.flights import summarize_flight
from surveillance.schemas.alerts import AlertPriority
from surveillance.schemas.drone import MissionStatus
from surveillance.schemas.vision import ClassificationLabel

LABEL_ORDER = [label.value for label in ClassificationLabel] + [UNCLASSIFIED]
PRIORITY_ORDER = [p.value for p in (AlertPriority.HIGH, AlertPriority.MEDIUM, AlertPriority.LOW)]
MAX_NOTABLE = 20
_ORDINARY = (None, ClassificationLabel.NORMAL)  # unclassified events are not "notable"
MAX_LISTED_ALERTS = 20
MAX_FLIGHT_SUMMARIES = 50


class ReportService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.analytics = ActivityAnalytics(conn)
        self.props = PropertyRepository(conn)
        self.alerts = AlertRepository(conn)
        self.drones = DroneRepository(conn)

    # ------------------------------------------------------------------ report

    def build_report(
        self, property_id: UUID, rng: TimeRange, now: datetime | None = None
    ) -> dict[str, Any]:
        prop = self.props.get_property(property_id)
        if prop is None:
            raise ValueError(f"Property {property_id} not found.")
        current = ensure_utc(now or datetime.now(UTC))
        tz = get_zone_info(prop.timezone)
        names = self.analytics.zone_names(property_id)
        facts = self.analytics.facts(property_id, rng)
        notes: list[str] = []
        if rng.to_dict(current)["in_progress"]:
            notes.append("The period is still in progress; figures cover it up to now.")

        activity = self._activity_section(facts, names, tz, notes)
        alerts = self._alerts_section(property_id, rng, tz, notes)
        patrols = self._patrols_section(property_id, rng, notes)
        drones = self._drones_section(property_id, current)

        return {
            "property": {"id": str(prop.id), "name": prop.name, "timezone": prop.timezone},
            "period": rng.to_dict(current),
            "generated_at": current.isoformat(),
            "activity": activity,
            "alerts": alerts,
            "patrols": patrols,
            "drones": drones,
            "evidence": {
                "event_ids": [e["event_id"] for e in activity["notable_events"]],
                "alert_ids": [a["alert_id"] for a in alerts["listed"]],
                "media_ids": sorted(
                    {m for e in activity["notable_events"] for m in e["evidence_media_ids"]}
                ),
            },
            "data_notes": notes,
            "simulated_drones_only": True,
        }

    def _activity_section(
        self, facts: list[EventFact], names: dict[UUID, str], tz: Any, notes: list[str]
    ) -> dict[str, Any]:
        by_label = count_by(facts, label_name)
        per_zone: dict[UUID, list[EventFact]] = defaultdict(list)
        for f in facts:
            per_zone[f.zone_id].append(f)
        zones = [
            {
                "zone_id": str(zone_id),
                "zone": names.get(zone_id, str(zone_id)),
                "events": len(items),
                "not_normal": sum(1 for f in items if f.label not in _ORDINARY),
                "by_label": count_by(items, label_name),
                **dwell_stats(items),
            }
            for zone_id, items in per_zone.items()
        ]
        zones.sort(key=lambda z: (-z["events"], z["zone"]))

        notable = [f for f in facts if f.label not in _ORDINARY]
        notable.sort(key=lambda f: (-LABEL_SEVERITY[f.label], f.start_time))  # type: ignore[index]
        if len(notable) > MAX_NOTABLE:
            notes.append(
                f"Notable events list shows the {MAX_NOTABLE} most serious of {len(notable)}; "
                "all counts are complete."
            )
        unclassified = by_label.get(UNCLASSIFIED, 0)
        if unclassified:
            notes.append(f"{unclassified} event(s) have no classification yet.")
        return {
            "total_events": len(facts),
            "by_label": {k: by_label.get(k, 0) for k in LABEL_ORDER},
            "human_verified": sum(1 for f in facts if f.human_verified),
            "by_zone": zones,
            "by_object_class": count_by(facts, lambda f: f.object_class),
            "by_activity_type": count_by(facts, lambda f: f.activity_type.value),
            **dwell_stats(facts),
            "notable_events": [
                {
                    "event_id": str(f.id),
                    "time_local": f.start_time.astimezone(tz).isoformat(timespec="seconds"),
                    "zone": names.get(f.zone_id, str(f.zone_id)),
                    "object_class": f.object_class,
                    "activity_type": f.activity_type.value,
                    "duration_sec": round(f.duration_sec, 1),
                    "label": label_name(f),
                    "model_label": f.model_label.value if f.model_label else None,
                    "human_verified": f.human_verified,
                    "confidence": round(f.confidence, 3),
                    "evidence_media_ids": [str(m) for m in f.evidence_media_ids],
                }
                for f in notable[:MAX_NOTABLE]
            ],
        }

    def _alerts_section(
        self, property_id: UUID, rng: TimeRange, tz: Any, notes: list[str]
    ) -> dict[str, Any]:
        counts = self.alerts.count_alerts(property_id, rng.start, rng.end)
        by_priority = {p: 0 for p in PRIORITY_ORDER}
        by_status: dict[str, int] = defaultdict(int)
        by_source: dict[str, int] = defaultdict(int)
        for priority, status, source, n in counts:
            by_priority[priority.value] += n
            by_status[status.value] += n
            by_source[source.value] += n
        total = sum(by_priority.values())
        important = [
            a
            for a in self.alerts.list_alerts(
                property_id, since=rng.start, until=rng.end, limit=10_000
            )
            if a.priority in (AlertPriority.HIGH, AlertPriority.MEDIUM)
        ]
        important.sort(key=lambda a: (-a.priority.rank, a.created_at))
        if len(important) > MAX_LISTED_ALERTS:
            notes.append(
                f"Alert list shows {MAX_LISTED_ALERTS} of {len(important)} HIGH/MEDIUM alerts."
            )
        active_now = self.alerts.count_active_by_priority(property_id)
        return {
            "created_in_period": total,
            "by_priority": by_priority,
            "by_current_status": dict(by_status),
            "by_source": dict(by_source),
            "listed": [
                {
                    "alert_id": str(a.id),
                    "created_local": ensure_utc(a.created_at)
                    .astimezone(tz)
                    .isoformat(timespec="seconds"),
                    "priority": a.priority.value,
                    "status": a.status.value,
                    "title": a.title,
                    "reason": a.reason,
                    "occurrence_count": a.occurrence_count,
                    "escalation_level": a.escalation_level,
                    "evidence_refs": a.evidence_refs,
                }
                for a in important[:MAX_LISTED_ALERTS]
            ],
            "active_now_by_priority": {p: active_now.get(p, 0) for p in PRIORITY_ORDER},
        }

    def _patrols_section(
        self, property_id: UUID, rng: TimeRange, notes: list[str]
    ) -> dict[str, Any]:
        missions = self.drones.list_missions(
            property_id, created_since=rng.start, created_until=rng.end, limit=10_000
        )
        flown = [m for m in missions if m.started_at is not None]
        flights = [
            summarize_flight(m, self.drones.list_mission_telemetry(m.id, limit=None), 2)
            for m in flown[:MAX_FLIGHT_SUMMARIES]
        ]
        if len(flown) > MAX_FLIGHT_SUMMARIES:
            notes.append(
                f"Flight totals cover the {MAX_FLIGHT_SUMMARIES} most recent of {len(flown)} "
                "flown missions."
            )
        with_data = [f for f in flights if f["samples"]]
        return {
            "missions_created": len(missions),
            "by_status": count_by_status(missions),
            "flown": len(flown),
            "total_flight_sec": round(sum(f["flight_duration_sec"] for f in with_data), 1),
            "total_distance_m": round(sum(f["distance_m"] for f in with_data), 1),
            "interrupted": [
                {
                    "mission_id": str(m.id),
                    "reason": m.interruption_reason,
                    "waypoints_completed": m.completed_waypoints,
                    "waypoint_count": len(m.waypoints),
                }
                for m in missions
                if m.status == MissionStatus.INTERRUPTED
            ],
        }

    def _drones_section(self, property_id: UUID, now: datetime) -> list[dict[str, Any]]:
        result = []
        for d in self.drones.list_drones(property_id):
            tel = self.drones.get_latest_telemetry(d.id)
            result.append(
                {
                    "drone_id": str(d.id),
                    "callsign": d.callsign,
                    "status": d.status.value,
                    "battery_pct": round(tel.battery_pct, 1) if tel else None,
                    "telemetry_age_sec": (
                        round((now - ensure_utc(tel.time)).total_seconds()) if tel else None
                    ),
                    "as_of": "report generation time",
                }
            )
        return result

    # ------------------------------------------------------------------ comparison

    def compare(
        self,
        property_id: UUID,
        current: TimeRange,
        previous: TimeRange,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Exact differences between two periods (``current`` minus ``previous``)."""
        moment = ensure_utc(now or datetime.now(UTC))
        names = self.analytics.zone_names(property_id)
        a = self.analytics.facts(property_id, current)
        b = self.analytics.facts(property_id, previous)

        def delta(cur: dict[str, int], prev: dict[str, int], order: list[str] | None = None):
            keys = order or sorted(set(cur) | set(prev))
            return [
                {
                    "key": k,
                    "current": cur.get(k, 0),
                    "previous": prev.get(k, 0),
                    "change": cur.get(k, 0) - prev.get(k, 0),
                    "change_pct": _pct(cur.get(k, 0), prev.get(k, 0)),
                }
                for k in keys
                if cur.get(k, 0) or prev.get(k, 0) or order
            ]

        def zone_key(f: EventFact) -> str:
            return names.get(f.zone_id, str(f.zone_id))

        alerts_cur = self._priority_counts(property_id, current)
        alerts_prev = self._priority_counts(property_id, previous)
        notes = []
        if current.to_dict(moment)["in_progress"]:
            notes.append(
                "The current period is still in progress, so it is being compared with a "
                "complete earlier period."
            )
        hours_a = (current.end - current.start).total_seconds() / 3600
        hours_b = (previous.end - previous.start).total_seconds() / 3600
        if abs(hours_a - hours_b) > 0.01:
            notes.append(f"Periods differ in length ({hours_a:g} h vs {hours_b:g} h).")
        return {
            "current": current.to_dict(moment),
            "previous": previous.to_dict(moment),
            "events": {
                "current": len(a),
                "previous": len(b),
                "change": len(a) - len(b),
                "change_pct": _pct(len(a), len(b)),
            },
            "avg_dwell_sec": {
                "current": dwell_stats(a)["avg_dwell_sec"],
                "previous": dwell_stats(b)["avg_dwell_sec"],
            },
            "by_label": delta(count_by(a, label_name), count_by(b, label_name), LABEL_ORDER),
            "by_zone": delta(count_by(a, zone_key), count_by(b, zone_key)),
            "by_object_class": delta(
                count_by(a, lambda f: f.object_class), count_by(b, lambda f: f.object_class)
            ),
            "alerts_by_priority": delta(alerts_cur, alerts_prev, PRIORITY_ORDER),
            "data_notes": notes,
        }

    def _priority_counts(self, property_id: UUID, rng: TimeRange) -> dict[str, int]:
        result: dict[str, int] = defaultdict(int)
        for priority, _, _, n in self.alerts.count_alerts(property_id, rng.start, rng.end):
            result[priority.value] += n
        return dict(result)


def count_by_status(missions: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for m in missions:
        counts[m.status.value] += 1
    return dict(counts)


def _pct(current: int, previous: int) -> float | None:
    """Percentage change; None when the previous value is zero (undefined)."""
    return None if previous == 0 else round(100.0 * (current - previous) / previous, 1)
