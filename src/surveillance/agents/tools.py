"""Shared, tenant-scoped LangChain tools used by the DeepAgents orchestrator and specialists.

Design:
- Every toolkit is bound to one authenticated caller (``TokenPayload``). Each tool checks
  property access in code before touching data; isolation never relies on the prompt.
- Business logic lives in plain methods that return dicts (reusable by APIs and tests);
  the ``@tool`` wrappers are thin and only add descriptions for the LLM.
- Tool errors (bad ids, bad enum values, denied access) are returned as ``{"error": ...}``
  JSON so the model can correct itself instead of crashing the graph.
- A lock serializes access to the shared SQLite connection, because LangGraph may run
  tool calls in parallel threads.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from enum import Enum
from typing import Any, TypeVar
from uuid import UUID

from langchain_core.tools import BaseTool, tool

from surveillance.core.security import AuthError, Role, TokenPayload, authorize_property_access
from surveillance.core.timeranges import TimeRange, TimeRangeResolver
from surveillance.db.repositories import (
    AlertRepository,
    DroneRepository,
    EventRepository,
    NotificationRepository,
    PropertyRepository,
)
from surveillance.drones.mission_service import MissionError, PatrolMissionService
from surveillance.reporting import ActivityAnalytics, Dimension, ReportService, summarize_flight
from surveillance.reporting.ranges import parse_period, range_for, resolver_for
from surveillance.schemas.alerts import AlertPriority, AlertStatus
from surveillance.schemas.drone import MissionStatus, TriggerType
from surveillance.schemas.vision import ActivityType, ClassificationLabel
from surveillance.storage.vector_store import BaseVectorStore

E = TypeVar("E", bound=Enum)

DEFAULT_MAX_RESULTS = 50
_EXPECTED_ERRORS = (AuthError, MissionError, ValueError)


def parse_enum(enum_cls: type[E], value: str) -> E:
    """Case-insensitive enum lookup with a helpful error listing allowed values."""
    wanted = value.strip().lower()
    for member in enum_cls:
        if str(member.value).lower() == wanted:
            return member
    allowed = ", ".join(str(m.value) for m in enum_cls)
    raise ValueError(f"Invalid value '{value}'. Allowed values: {allowed}.")


def parse_uuid(value: str, label: str) -> UUID:
    try:
        return UUID(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"'{value}' is not a valid {label} (expected a UUID).") from exc


class SurveillanceToolkit:
    """Factory for tools bound to one caller, one DB connection, and shared services."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        actor: TokenPayload,
        vector_store: BaseVectorStore | None = None,
        mission_service: PatrolMissionService | None = None,
        max_results: int = DEFAULT_MAX_RESULTS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """``clock`` returns the current time (injectable for tests)."""
        self.actor = actor
        self.clock = clock or (lambda: datetime.now(UTC))
        self.analytics = ActivityAnalytics(conn)
        self.reports = ReportService(conn)
        self.notifications = NotificationRepository(conn)
        self.props = PropertyRepository(conn)
        self.drones = DroneRepository(conn)
        self.events = EventRepository(conn)
        self.alerts = AlertRepository(conn)
        self.vector_store = vector_store
        self.missions = mission_service or PatrolMissionService(conn)
        self.max_results = max_results
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ business logic

    def authorized_properties(self) -> dict[str, Any]:
        allowed = None if self.actor.role == Role.ADMIN else self.actor.property_ids
        props = self.props.list_properties(allowed_ids=allowed)
        return {
            "role": self.actor.role.value,
            "properties": [
                {"id": str(p.id), "name": p.name, "timezone": p.timezone} for p in props
            ],
        }

    def property_config(self, property_id: str) -> dict[str, Any]:
        pid = self._authorize(property_id)
        prop = self.props.get_property(pid)
        if not prop:
            return {"error": f"Property '{property_id}' not found."}
        zones = self.props.list_zones(pid)
        return {
            "property": prop.model_dump(mode="json"),
            "zones": [z.model_dump(mode="json") for z in zones],
            "drones": [d.model_dump(mode="json") for d in self.drones.list_drones(pid)],
        }

    def drone_status(self, property_id: str, drone_id: str | None = None) -> dict[str, Any]:
        pid = self._authorize(property_id)
        if drone_id:
            ids = [parse_uuid(drone_id, "drone_id")]
        else:
            ids = [d.id for d in self.drones.list_drones(pid)]
        if not ids:
            return {"drones": [], "message": "No drones registered for this property."}
        return {"drones": [self.missions.drone_status(pid, d).to_dict() for d in ids]}

    def activity_events(
        self,
        property_id: str,
        zone_id: str | None = None,
        object_class: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
        limit: int = DEFAULT_MAX_RESULTS,
        activity_type: str | None = None,
        label: str | None = None,
        period: str | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        cap = self._cap(limit)
        start, end, rng = self._bounds(pid, period, on, start_iso, end_iso)
        events = self.events.query_activity_events(
            property_id=pid,
            zone_id=parse_uuid(zone_id, "zone_id") if zone_id else None,
            start_time=start,
            end_time=end,
            object_class=object_class,
            limit=cap + 1,
            activity_type=parse_enum(ActivityType, activity_type) if activity_type else None,
            label=parse_enum(ClassificationLabel, label) if label else None,
        )
        truncated = len(events) > cap
        events = events[:cap]
        result: dict[str, Any] = {"range": rng.to_dict(self.clock()) if rng else None}
        if not events:
            return {**result, "events": [], "message": "No matching records available."}
        names = self.analytics.zone_names(pid)
        classifications = self.events.get_latest_classifications([e.id for e in events])
        return {
            **result,
            "events": [
                {
                    "event": e.model_dump(mode="json"),
                    "zone_name": names.get(e.zone_id),
                    "classification": (
                        classifications[e.id].model_dump(mode="json")
                        if e.id in classifications
                        else None
                    ),
                }
                for e in events
            ],
            "truncated": truncated,
            "message": (
                f"Showing the first {cap} events only. Use summarize_activity for exact "
                "totals, or narrow the range."
                if truncated
                else None
            ),
        }

    def semantic_search(
        self, property_id: str, query_text: str, zone_id: str | None = None, n_results: int = 5
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        if self.vector_store is None:
            return {"results": [], "message": "Vector store is not configured."}
        hits = self.vector_store.query(
            property_id=pid,
            query_text=query_text,
            n_results=self._cap(n_results),
            zone_id=parse_uuid(zone_id, "zone_id") if zone_id else None,
        )
        return {"results": hits}

    def list_alerts(
        self,
        property_id: str,
        priority: str | None = None,
        status: str | None = None,
        limit: int = DEFAULT_MAX_RESULTS,
        zone_id: str | None = None,
        active_only: bool = False,
        period: str | None = None,
        on: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        cap = self._cap(limit)
        start, end, rng = self._bounds(pid, period, on, start_iso, end_iso)
        alerts = self.alerts.list_alerts(
            property_id=pid,
            priority=parse_enum(AlertPriority, priority) if priority else None,
            status=parse_enum(AlertStatus, status) if status else None,
            zone_id=parse_uuid(zone_id, "zone_id") if zone_id else None,
            active_only=active_only,
            since=start,
            until=end,
            limit=cap + 1,
        )
        result: dict[str, Any] = {"range": rng.to_dict(self.clock()) if rng else None}
        if not alerts:
            return {**result, "alerts": [], "message": "No matching alerts found."}
        return {
            **result,
            "alerts": [a.model_dump(mode="json") for a in alerts[:cap]],
            "truncated": len(alerts) > cap,
        }

    def alert_details(self, property_id: str, alert_id: str) -> dict[str, Any]:
        pid = self._authorize(property_id)
        aid = parse_uuid(alert_id, "alert_id")
        alert = self.alerts.get_alert(pid, aid)
        if alert is None:
            return {"error": f"Alert {alert_id} not found for this property."}
        deliveries = self.notifications.list_for_alert(aid)
        return {
            "alert": alert.model_dump(mode="json"),
            "history": [e.model_dump(mode="json") for e in self.alerts.list_events(pid, aid)],
            "notifications": {
                "sent": sum(1 for n in deliveries if n.status == "sent"),
                "failed": sum(1 for n in deliveries if n.status == "failed"),
            },
        }

    def patrol_missions(
        self, property_id: str, status: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        missions = self.drones.list_missions(
            pid,
            status=parse_enum(MissionStatus, status) if status else None,
            limit=self._cap(limit),
        )
        if not missions:
            return {"missions": [], "message": "No matching patrol missions found."}
        return {
            "missions": [
                {
                    **m.model_dump(mode="json", exclude={"waypoints"}),
                    "waypoint_count": len(m.waypoints),
                }
                for m in missions
            ]
        }

    def propose_patrol(
        self,
        property_id: str,
        drone_id: str,
        trigger_type: str = "scheduled",
        zone_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        planned = self.missions.plan_mission(
            self.actor,
            pid,
            parse_uuid(drone_id, "drone_id"),
            parse_enum(TriggerType, trigger_type),
            [parse_uuid(z, "zone_id") for z in zone_ids] if zone_ids else None,
        )
        m = planned.mission
        return {
            "mission_id": str(m.id),
            "status": m.status.value,
            "safety_approved": m.safety_approved,
            "safety": planned.safety.to_dict(),
            "zone_ids": [str(z) for z in m.zone_ids],
            "waypoint_count": len(m.waypoints),
            "altitude_m": m.altitude_m,
            "speed_mps": m.speed_mps,
            "plan_summary": m.plan_summary,
            "next_step": (
                "A human operator must review and approve this mission before it can fly."
                if m.safety_approved
                else "The plan failed safety checks and cannot be approved as-is."
            ),
        }

    def time_range(
        self,
        property_id: str,
        period: str,
        on: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        resolver = self._resolver(pid)
        now = self.clock()
        rng = resolver.resolve(parse_period(period), now, on, start, end)
        return {
            "now_local": resolver.now_local(now).isoformat(timespec="seconds"),
            "range": rng.to_dict(now),
            "previous_range": resolver.previous(rng).to_dict(now),
        }

    def activity_summary(
        self,
        property_id: str,
        group_by: list[str] | None = None,
        period: str | None = None,
        on: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
        zone_id: str | None = None,
        object_class: str | None = None,
        activity_type: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        rng = self._require_range(pid, period, on, start_iso, end_iso)
        dims = [parse_enum(Dimension, d) for d in (group_by or ["zone"])]
        summary = self.analytics.summarize(
            pid,
            rng,
            dims,
            zone_id=parse_uuid(zone_id, "zone_id") if zone_id else None,
            object_class=object_class,
            activity_type=parse_enum(ActivityType, activity_type) if activity_type else None,
            label=parse_enum(ClassificationLabel, label) if label else None,
        )
        return {"range": rng.to_dict(self.clock()), **summary}

    def mission_flight(self, property_id: str, mission_id: str) -> dict[str, Any]:
        pid = self._authorize(property_id)
        mission = self.drones.get_mission(pid, parse_uuid(mission_id, "mission_id"))
        if mission is None:
            return {"error": f"Mission {mission_id} not found for this property."}
        samples = self.drones.list_mission_telemetry(mission.id, limit=None)
        return summarize_flight(mission, samples)

    def property_report(
        self,
        property_id: str,
        period: str | None = None,
        on: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        rng = self._require_range(pid, period, on, start_iso, end_iso)
        return self.reports.build_report(pid, rng, self.clock())

    def period_comparison(
        self,
        property_id: str,
        period: str | None = None,
        on: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
        compare_period: str | None = None,
        compare_on: str | None = None,
        compare_start_iso: str | None = None,
        compare_end_iso: str | None = None,
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        current = self._require_range(pid, period, on, start_iso, end_iso)
        if compare_period or compare_on or compare_start_iso or compare_end_iso:
            previous = self._require_range(
                pid, compare_period, compare_on, compare_start_iso, compare_end_iso
            )
        else:
            previous = self._resolver(pid).previous(current)
        return self.reports.compare(pid, current, previous, self.clock())

    def approval_request(
        self, action_summary: str, property_id: str, reason: str
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        return {
            "status": "approval_requested",
            "property_id": str(pid),
            "action_summary": action_summary,
            "reason": reason,
        }

    # ------------------------------------------------------------------ LangChain tools

    def build_tools(self) -> dict[str, BaseTool]:
        """Return named LangChain tools bound to this caller and connection."""
        call = self._call

        @tool
        def list_authorized_properties() -> str:
            """List the properties (id, name, timezone) the current user may access."""
            return call(self.authorized_properties)

        @tool
        def resolve_time_range(
            property_id: str,
            period: str,
            on: str | None = None,
            start: str | None = None,
            end: str | None = None,
        ) -> str:
            """Current local time and the exact range for a period, in the property timezone.

            period: today | yesterday | this_week | last_week | this_month | last_month |
            last_24h | last_7d | last_30d | date (needs on=YYYY-MM-DD) | custom (needs start
            and end: dates, end date inclusive, or local date-times like 2026-12-17T22:00).
            Returns now_local, range (start/end with local and UTC times; end is exclusive)
            and previous_range (the period before it, for comparisons). Always use this
            instead of calculating dates yourself.
            """
            return call(self.time_range, property_id, period, on, start, end)

        @tool
        def list_properties_and_zones(property_id: str) -> str:
            """Get a property's configuration, monitoring zones, and registered drones."""
            return call(self.property_config, property_id)

        @tool
        def get_latest_drone_telemetry(property_id: str, drone_id: str | None = None) -> str:
            """Latest telemetry and safety assessment for one or all drones of a property.

            The assessment answers: how long the drone can continue (continue_for_sec),
            whether battery is sufficient (battery_sufficient, deficit_sec), when it must
            return home (rth_due_at), and whether another drone is needed
            (needs_additional_drone, standby_drone_ids). This is the current state only;
            use get_mission_flight_summary for past flights.
            """
            return call(self.drone_status, property_id, drone_id)

        @tool
        def get_mission_flight_summary(property_id: str, mission_id: str) -> str:
            """Recorded flight-controller data for one mission: battery at start, lowest and
            end, flight duration, distance, GPS/link/camera problems, warnings, end position,
            and a downsampled track. Use for questions about past patrols."""
            return call(self.mission_flight, property_id, mission_id)

        @tool
        def query_activity_events(
            property_id: str,
            zone_id: str | None = None,
            object_class: str | None = None,
            activity_type: str | None = None,
            label: str | None = None,
            period: str | None = None,
            on: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
            limit: int = DEFAULT_MAX_RESULTS,
        ) -> str:
            """Individual activity events (with zone name and latest classification).

            Time: give period/on (as in resolve_time_range) or start_iso/end_iso (without a
            UTC offset they are property local time; end is exclusive). Filters:
            activity_type transit | stationary | loitering; label NORMAL | UNUSUAL |
            SUSPICIOUS | UNKNOWN | DANGEROUS (effective label: human corrections win).
            At most 50 events are returned; for counts and totals use summarize_activity.
            """
            return call(
                self.activity_events,
                property_id,
                zone_id,
                object_class,
                start_iso,
                end_iso,
                limit,
                activity_type,
                label,
                period,
                on,
            )

        @tool
        def summarize_activity(
            property_id: str,
            group_by: list[str] | None = None,
            period: str | None = None,
            on: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
            zone_id: str | None = None,
            object_class: str | None = None,
            activity_type: str | None = None,
            label: str | None = None,
        ) -> str:
            """Exact event counts and dwell statistics over every matching event (never
            truncated). group_by: one to three of zone | object_class | activity_type |
            label | local_hour | local_date (default zone). A time range is required:
            period/on or start_iso and end_iso. Filters as in query_activity_events."""
            return call(
                self.activity_summary,
                property_id,
                group_by,
                period,
                on,
                start_iso,
                end_iso,
                zone_id,
                object_class,
                activity_type,
                label,
            )

        @tool
        def semantic_search_activities(
            property_id: str,
            query_text: str,
            zone_id: str | None = None,
            n_results: int = 5,
        ) -> str:
            """Semantic search over stored activity narratives for one property."""
            return call(self.semantic_search, property_id, query_text, zone_id, n_results)

        @tool
        def list_alerts(
            property_id: str,
            priority: str | None = None,
            status: str | None = None,
            zone_id: str | None = None,
            active_only: bool = False,
            period: str | None = None,
            on: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
            limit: int = DEFAULT_MAX_RESULTS,
        ) -> str:
            """List alerts for a property, newest first.

            priority: HIGH | MEDIUM | LOW. status: open | acknowledged | escalated |
            resolved | suppressed. active_only: open, acknowledged or escalated. Time filters
            (period/on or start_iso/end_iso) apply to when the alert was created.
            """
            return call(
                self.list_alerts,
                property_id,
                priority,
                status,
                limit,
                zone_id,
                active_only,
                period,
                on,
                start_iso,
                end_iso,
            )

        @tool
        def get_alert_details(property_id: str, alert_id: str) -> str:
            """One alert with its full history (created, merged sightings, upgrades,
            acknowledgements, escalations, resolution) and notification delivery counts."""
            return call(self.alert_details, property_id, alert_id)

        @tool
        def list_patrol_missions(
            property_id: str, status: str | None = None, limit: int = 20
        ) -> str:
            """List patrol missions for a property, newest first, with progress and reasons.

            status: planned | approved | active | paused | interrupted | completed | aborted.
            """
            return call(self.patrol_missions, property_id, status, limit)

        @tool
        def generate_property_report(
            property_id: str,
            period: str | None = None,
            on: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
        ) -> str:
            """Complete report for a period, computed exactly from stored records: activity
            by label, zone, class and type; notable (non-NORMAL) events with evidence;
            alerts by priority and status; patrols and interruptions; current drone state;
            evidence IDs; data notes. Present it; do not recompute it."""
            return call(self.property_report, property_id, period, on, start_iso, end_iso)

        @tool
        def compare_periods(
            property_id: str,
            period: str | None = None,
            on: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
            compare_period: str | None = None,
            compare_on: str | None = None,
            compare_start_iso: str | None = None,
            compare_end_iso: str | None = None,
        ) -> str:
            """Exact differences between a period and an earlier one (events, labels, zones,
            object classes, alerts by priority). Without compare_* arguments the earlier
            period is the one immediately before (yesterday for today, last week for
            this_week). Percentages are null when the earlier count is zero."""
            return call(
                self.period_comparison,
                property_id,
                period,
                on,
                start_iso,
                end_iso,
                compare_period,
                compare_on,
                compare_start_iso,
                compare_end_iso,
            )

        @tool
        def propose_patrol_plan(
            property_id: str,
            drone_id: str,
            trigger_type: str = "scheduled",
            zone_ids: list[str] | None = None,
        ) -> str:
            """Plan and safety-check a patrol mission. It is saved as PLANNED, never flown.

            trigger_type: scheduled (all due zones) | event (zone_ids first, then entry/exit
            zones) | manual (exactly zone_ids). Only operators/admins may propose plans.
            A human must approve the mission outside this conversation before it can fly.
            """
            return call(self.propose_patrol, property_id, drone_id, trigger_type, zone_ids)

        @tool
        def request_human_approval(action_summary: str, property_id: str, reason: str) -> str:
            """Ask a human to approve a consequential action. Approval records consent only;
            the action itself is still performed by a person in the dashboard."""
            return call(self.approval_request, action_summary, property_id, reason)

        tools = [
            list_authorized_properties,
            resolve_time_range,
            list_properties_and_zones,
            get_latest_drone_telemetry,
            get_mission_flight_summary,
            query_activity_events,
            summarize_activity,
            semantic_search_activities,
            list_alerts,
            get_alert_details,
            list_patrol_missions,
            generate_property_report,
            compare_periods,
            propose_patrol_plan,
            request_human_approval,
        ]
        return {t.name: t for t in tools}

    # ------------------------------------------------------------------ helpers

    def _authorize(self, property_id: str) -> UUID:
        pid = parse_uuid(property_id, "property_id")
        authorize_property_access(self.actor, pid)
        return pid

    def _resolver(self, pid: UUID) -> TimeRangeResolver:
        return resolver_for(self.props, pid)

    def _bounds(
        self,
        pid: UUID,
        period: str | None,
        on: str | None,
        start_iso: str | None,
        end_iso: str | None,
    ) -> tuple[datetime | None, datetime | None, TimeRange | None]:
        """Optional bounds: a named period, or open/closed explicit times."""
        if period or on:
            rng = self._require_range(pid, period, on, start_iso, end_iso)
            return rng.start, rng.end, rng
        if start_iso and end_iso:
            rng = self._require_range(pid, None, None, start_iso, end_iso)
            return rng.start, rng.end, rng
        resolver = self._resolver(pid)
        start = resolver.boundary(start_iso, is_end=False) if start_iso else None
        end = resolver.boundary(end_iso, is_end=True) if end_iso else None
        return start, end, None

    def _require_range(
        self,
        pid: UUID,
        period: str | None,
        on: str | None,
        start_iso: str | None,
        end_iso: str | None,
    ) -> TimeRange:
        return range_for(self._resolver(pid), self.clock(), period, on, start_iso, end_iso)

    def _cap(self, requested: int) -> int:
        return max(1, min(int(requested), self.max_results))

    def _call(self, fn: Callable[..., dict[str, Any]], *args: Any) -> str:
        with self._lock:
            try:
                result = fn(*args)
            except _EXPECTED_ERRORS as exc:
                result = {"error": str(exc)}
        return json.dumps(result, default=str)
