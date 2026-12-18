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
from enum import Enum
from typing import Any, TypeVar
from uuid import UUID

from langchain_core.tools import BaseTool, tool

from surveillance.core.security import AuthError, Role, TokenPayload, authorize_property_access
from surveillance.core.timeutil import parse_iso_utc
from surveillance.db.repositories import (
    AlertRepository,
    DroneRepository,
    EventRepository,
    PropertyRepository,
)
from surveillance.drones.mission_service import MissionError, PatrolMissionService
from surveillance.schemas.alerts import AlertPriority, AlertStatus
from surveillance.schemas.drone import MissionStatus, TriggerType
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
    ) -> None:
        self.actor = actor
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
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        cap = self._cap(limit)
        events = self.events.query_activity_events(
            property_id=pid,
            zone_id=parse_uuid(zone_id, "zone_id") if zone_id else None,
            start_time=parse_iso_utc(start_iso) if start_iso else None,
            end_time=parse_iso_utc(end_iso) if end_iso else None,
            object_class=object_class,
            limit=cap + 1,
        )
        truncated = len(events) > cap
        events = events[:cap]
        if not events:
            return {"events": [], "message": "No matching records available."}
        classifications = self.events.get_latest_classifications([e.id for e in events])
        return {
            "events": [
                {
                    "event": e.model_dump(mode="json"),
                    "classification": (
                        classifications[e.id].model_dump(mode="json")
                        if e.id in classifications
                        else None
                    ),
                }
                for e in events
            ],
            "truncated": truncated,
            "message": f"Showing first {cap} events; narrow the time range." if truncated else None,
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
    ) -> dict[str, Any]:
        pid = self._authorize(property_id)
        alerts = self.alerts.list_alerts(
            property_id=pid,
            priority=parse_enum(AlertPriority, priority) if priority else None,
            status=parse_enum(AlertStatus, status) if status else None,
        )
        if not alerts:
            return {"alerts": [], "message": "No matching alerts found."}
        cap = self._cap(limit)
        return {
            "alerts": [a.model_dump(mode="json") for a in alerts[:cap]],
            "truncated": len(alerts) > cap,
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
        def list_properties_and_zones(property_id: str) -> str:
            """Get a property's configuration, monitoring zones, and registered drones."""
            return call(self.property_config, property_id)

        @tool
        def get_latest_drone_telemetry(property_id: str, drone_id: str | None = None) -> str:
            """Latest telemetry and safety assessment for one or all drones of a property.

            The assessment answers: how long the drone can continue (continue_for_sec),
            whether battery is sufficient (battery_sufficient, deficit_sec), when it must
            return home (rth_due_at), and whether another drone is needed
            (needs_additional_drone, standby_drone_ids).
            """
            return call(self.drone_status, property_id, drone_id)

        @tool
        def query_activity_events(
            property_id: str,
            zone_id: str | None = None,
            object_class: str | None = None,
            start_iso: str | None = None,
            end_iso: str | None = None,
            limit: int = DEFAULT_MAX_RESULTS,
        ) -> str:
            """Query stored activity events (with latest classification) for a property.

            Times are ISO-8601; without an offset they are treated as UTC.
            Events are matched by start time. Results are capped; narrow the range if truncated.
            """
            return call(
                self.activity_events, property_id, zone_id, object_class, start_iso, end_iso, limit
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
            limit: int = DEFAULT_MAX_RESULTS,
        ) -> str:
            """List alerts for a property, newest first.

            priority: HIGH | MEDIUM | LOW. status: open | acknowledged | escalated |
            resolved | suppressed. Both are case-insensitive and optional.
            """
            return call(self.list_alerts, property_id, priority, status, limit)

        @tool
        def list_patrol_missions(
            property_id: str, status: str | None = None, limit: int = 20
        ) -> str:
            """List patrol missions for a property, newest first, with progress and reasons.

            status: planned | approved | active | paused | interrupted | completed | aborted.
            """
            return call(self.patrol_missions, property_id, status, limit)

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
            """Request human-in-the-loop approval before a consequential operational action."""
            return call(self.approval_request, action_summary, property_id, reason)

        tools = [
            list_authorized_properties,
            list_properties_and_zones,
            get_latest_drone_telemetry,
            query_activity_events,
            semantic_search_activities,
            list_alerts,
            list_patrol_missions,
            propose_patrol_plan,
            request_human_approval,
        ]
        return {t.name: t for t in tools}

    # ------------------------------------------------------------------ helpers

    def _authorize(self, property_id: str) -> UUID:
        pid = parse_uuid(property_id, "property_id")
        authorize_property_access(self.actor, pid)
        return pid

    def _cap(self, requested: int) -> int:
        return max(1, min(int(requested), self.max_results))

    def _call(self, fn: Callable[..., dict[str, Any]], *args: Any) -> str:
        with self._lock:
            try:
                result = fn(*args)
            except _EXPECTED_ERRORS as exc:
                result = {"error": str(exc)}
        return json.dumps(result, default=str)
