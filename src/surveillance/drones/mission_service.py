"""Patrol mission lifecycle: plan -> safety check -> human approval -> supervised flight.

State machine::

    PLANNED --(human approve, safety OK)--> APPROVED --(run)--> ACTIVE --> COMPLETED
       |                                       |                  |
       +-------------(abort)-------------------+                  +--> INTERRUPTED (RTH / landing)
                                                                          |
                                         resume -> new PLANNED mission <--+

Only humans with the operator or admin role can approve a mission. Agents may *propose*
plans but can never approve or fly them.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from surveillance.config import get_settings
from surveillance.core.audit import AuditRecord
from surveillance.core.geometry import haversine_m
from surveillance.core.security import Role, TokenPayload, authorize_property_access
from surveillance.core.timeutil import ensure_utc
from surveillance.db.repositories.audit_repo import AuditRepository
from surveillance.db.repositories.drone_repo import DroneRepository
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.db.session import db_transaction
from surveillance.drones.adapter import DroneAdapter, FlightPhase
from surveillance.drones.limits import FlightLimits
from surveillance.drones.planner import PatrolPlan, PatrolPlanner, estimate_route
from surveillance.drones.safety import (
    EnduranceAssessment,
    FlightAction,
    SafetyReport,
    SafetyValidator,
)
from surveillance.schemas.drone import (
    Drone,
    DroneStatus,
    MissionStatus,
    PatrolMission,
    TelemetrySample,
    TriggerType,
)
from surveillance.schemas.property import MonitoringZone, Property

logger = logging.getLogger(__name__)

MISSION_CONTROL_ROLES = {Role.OPERATOR, Role.ADMIN}
SYSTEM_ACTOR = "system:mission-supervisor"


SafetyEventListener = Callable[[PatrolMission, Drone, dict[str, Any], TelemetrySample], object]


class MissionError(RuntimeError):
    """Raised when a mission operation is not allowed in the mission's current state."""


@dataclass
class PlannedMission:
    mission: PatrolMission
    safety: SafetyReport
    plan: PatrolPlan | None = None


@dataclass
class MissionRunResult:
    mission: PatrolMission
    final_phase: FlightPhase
    simulated: bool
    telemetry_samples: int
    safety_events: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DroneStatusReport:
    drone: Drone
    telemetry: TelemetrySample | None
    active_mission: PatrolMission | None
    assessment: EnduranceAssessment | None
    standby_drone_ids: list[UUID]

    def to_dict(self) -> dict[str, Any]:
        return {
            "drone": self.drone.model_dump(mode="json"),
            "latest_telemetry": self.telemetry.model_dump(mode="json") if self.telemetry else None,
            "active_mission_id": str(self.active_mission.id) if self.active_mission else None,
            "assessment": self.assessment.to_dict() if self.assessment else None,
            "standby_drone_ids": [str(d) for d in self.standby_drone_ids],
            "message": None if self.telemetry else "Telemetry unavailable for this drone.",
        }


class PatrolMissionService:
    """Coordinates planner, safety validator, repositories, audit log, and drone adapters."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        limits: FlightLimits | None = None,
        planner: PatrolPlanner | None = None,
        validator: SafetyValidator | None = None,
        telemetry_interval_sec: float | None = None,
        on_safety_event: SafetyEventListener | None = None,
    ) -> None:
        """``on_safety_event`` is called after each automatic RTH/landing is committed,
        e.g. ``AlertService.raise_drone_safety_alert``. Listener errors never affect flight."""
        self.conn = conn
        self.on_safety_event = on_safety_event
        self.telemetry_interval_sec = (
            telemetry_interval_sec or get_settings().telemetry_interval_sec
        )
        self.limits = limits or FlightLimits.from_settings()
        self.planner = planner or PatrolPlanner(self.limits)
        self.validator = validator or SafetyValidator(self.limits)
        self.drones = DroneRepository(conn)
        self.properties = PropertyRepository(conn)
        self.audit = AuditRepository(conn)

    # ------------------------------------------------------------------ planning

    def plan_mission(
        self,
        actor: TokenPayload,
        property_id: UUID,
        drone_id: UUID,
        trigger_type: TriggerType = TriggerType.SCHEDULED,
        zone_ids: list[UUID] | None = None,
        now: datetime | None = None,
    ) -> PlannedMission:
        """Plan and safety-check a new mission. It is stored as PLANNED, awaiting approval."""
        authorize_property_access(actor, property_id, MISSION_CONTROL_ROLES)
        prop, drone, zones = self._load(property_id, drone_id)
        if trigger_type == TriggerType.SCHEDULED and not prop.schedule.enabled:
            raise MissionError(f"Scheduled patrols are disabled for property '{prop.name}'.")

        telemetry = self.drones.get_latest_telemetry(drone.id)
        skip = (
            self._recently_covered_zone_ids(prop, now or datetime.now(UTC))
            if trigger_type == TriggerType.SCHEDULED and not zone_ids
            else set()
        )
        plan = self.planner.plan(
            prop,
            zones,
            drone,
            trigger_type,
            target_zone_ids=zone_ids,
            battery_pct=telemetry.battery_pct if telemetry else 100.0,
            est_remaining_sec=telemetry.est_remaining_sec if telemetry else None,
            skip_zone_ids=skip,
        )
        mission = PatrolMission(
            property_id=prop.id,
            drone_id=drone.id,
            zone_ids=plan.zone_ids,
            trigger_type=trigger_type,
            waypoints=plan.waypoints,
            altitude_m=plan.altitude_m,
            speed_mps=plan.speed_mps,
            plan_summary=plan.summary(),
        )
        safety = self._check_and_store(actor, prop, drone, mission, telemetry, "mission.plan")
        return PlannedMission(mission=mission, safety=safety, plan=plan)

    def resume_mission(
        self,
        actor: TokenPayload,
        property_id: UUID,
        mission_id: UUID,
        drone_id: UUID | None = None,
    ) -> PlannedMission:
        """Create a recovery mission with only the unvisited waypoints of an interrupted one.

        ``drone_id`` may name a different (charged) drone to take over the remaining coverage.
        The recovery mission needs its own safety check and human approval.
        """
        authorize_property_access(actor, property_id, MISSION_CONTROL_ROLES)
        original = self._get_mission(property_id, mission_id)
        if original.status not in (MissionStatus.INTERRUPTED, MissionStatus.PAUSED):
            raise MissionError(
                f"Only interrupted or paused missions can be resumed (status: {original.status})."
            )
        remaining = original.remaining_waypoints
        if not remaining:
            raise MissionError("The mission has no unvisited waypoints left.")

        prop, drone, _ = self._load(property_id, drone_id or original.drone_id)
        telemetry = self.drones.get_latest_telemetry(drone.id)
        distance, duration = estimate_route(
            (drone.home_lat, drone.home_lon), remaining, original.speed_mps
        )
        zone_ids = list(dict.fromkeys(w.zone_id for w in remaining if w.zone_id is not None))
        recovery = PatrolMission(
            property_id=prop.id,
            drone_id=drone.id,
            zone_ids=zone_ids,
            trigger_type=original.trigger_type,
            waypoints=remaining,
            altitude_m=original.altitude_m,
            speed_mps=min(original.speed_mps, drone.capabilities.max_speed_mps),
            parent_mission_id=original.id,
            plan_summary={
                "estimated_distance_m": round(distance, 1),
                "estimated_duration_sec": round(duration, 1),
                "notes": [
                    f"Recovery of mission {original.id}: {len(remaining)} of "
                    f"{len(original.waypoints)} waypoints remaining."
                ],
            },
        )
        safety = self._check_and_store(
            actor, prop, drone, recovery, telemetry, "mission.resume_plan"
        )
        return PlannedMission(mission=recovery, safety=safety)

    # ------------------------------------------------------------------ human decisions

    def approve_mission(
        self, actor: TokenPayload, property_id: UUID, mission_id: UUID
    ) -> PatrolMission:
        """Human approval gate. Only safety-approved PLANNED missions can be approved."""
        authorize_property_access(actor, property_id, MISSION_CONTROL_ROLES)
        mission = self._get_mission(property_id, mission_id)
        if mission.status != MissionStatus.PLANNED:
            raise MissionError(f"Only planned missions can be approved (status: {mission.status}).")
        if not mission.safety_approved:
            raise MissionError("Mission failed the safety check and cannot be approved.")
        mission.status = MissionStatus.APPROVED
        mission.approved_by = actor.username
        with db_transaction(self.conn):
            self.drones.save_mission_state(mission)
            self._audit(actor.sub, "mission.approve", mission)
        return mission

    def abort_mission(
        self, actor: TokenPayload, property_id: UUID, mission_id: UUID, reason: str
    ) -> PatrolMission:
        """Cancel a mission that has not started flying."""
        authorize_property_access(actor, property_id, MISSION_CONTROL_ROLES)
        mission = self._get_mission(property_id, mission_id)
        if mission.status not in (MissionStatus.PLANNED, MissionStatus.APPROVED):
            raise MissionError(
                f"Only planned or approved missions can be aborted here (status: {mission.status})."
            )
        mission.status = MissionStatus.ABORTED
        mission.interruption_reason = f"Aborted by {actor.username}: {reason}"
        mission.ended_at = datetime.now(UTC)
        with db_transaction(self.conn):
            self.drones.save_mission_state(mission)
            self._audit(actor.sub, "mission.abort", mission, {"reason": reason})
        return mission

    # ------------------------------------------------------------------ execution

    def run_mission(
        self,
        property_id: UUID,
        mission_id: UUID,
        adapter: DroneAdapter,
        tick_sec: float | None = None,
        max_ticks: int | None = None,
    ) -> MissionRunResult:
        """Fly an APPROVED mission, supervising every telemetry sample until the drone lands.

        Telemetry is recorded and mission progress committed on every tick, so dashboards
        and the query agent always see current state.
        """
        tick_sec = tick_sec or self.telemetry_interval_sec
        mission = self._get_mission(property_id, mission_id)
        if mission.status != MissionStatus.APPROVED:
            raise MissionError(
                f"Mission must be approved before flight (status: {mission.status})."
            )
        prop, drone, _ = self._load(property_id, mission.drone_id)
        events: list[dict[str, Any]] = []
        samples = 0

        sample = adapter.read_telemetry()
        preflight = self.validator.validate_mission(mission, drone, prop, sample)
        if not preflight.approved:
            mission.status = MissionStatus.ABORTED
            mission.interruption_reason = "Pre-flight check failed: " + " ".join(
                preflight.violations
            )
            mission.ended_at = sample.time
            mission.plan_summary["preflight"] = preflight.to_dict()
            with db_transaction(self.conn):
                self.drones.record_telemetry(sample)
                self.drones.save_mission_state(mission)
                self._audit(SYSTEM_ACTOR, "mission.preflight_failed", mission)
            return MissionRunResult(mission, adapter.phase, adapter.is_simulated, 1, events)

        adapter.upload_mission(mission)
        adapter.start_mission()
        mission.status = MissionStatus.ACTIVE
        mission.started_at = sample.time
        with db_transaction(self.conn):
            self.drones.save_mission_state(mission)
            self.drones.update_drone_status(drone.id, DroneStatus.PATROLLING)
            self._audit(SYSTEM_ACTOR, "mission.start", mission, {"simulated": adapter.is_simulated})

        limit = max_ticks or self._default_tick_limit(preflight, tick_sec)
        phase = adapter.phase
        stop_reason: str | None = None
        last_action: str | None = None
        silent_sec = 0.0  # flight time since the last new telemetry sample
        overtime = False
        ticks = 0
        while phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
            if ticks >= limit:
                if overtime:
                    break  # commanded home but never arrived; handled as recovery below
                overtime = True
                limit += self._return_tick_limit(sample, drone, mission.speed_mps, tick_sec)
            ticks += 1

            fresh: TelemetrySample | None = None
            try:
                adapter.wait(tick_sec)
                fresh = adapter.read_telemetry()
                mission.completed_waypoints = adapter.waypoints_reached
                phase = adapter.phase
            except Exception:  # a failing link must not end supervision of an airborne drone
                logger.exception("Drone %s: telemetry read failed", drone.callsign)
            if fresh is not None and ensure_utc(fresh.time) > ensure_utc(sample.time):
                sample = fresh
                samples += 1
                silent_sec = 0.0
            else:
                fresh = None
                silent_sec += tick_sec

            event: dict[str, Any] | None = None
            if phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
                assessment = self.validator.assess(
                    sample,
                    drone,
                    mission.remaining_waypoints,
                    mission.speed_mps,
                    prop.boundary,
                    silent_sec=silent_sec,
                )
                if (
                    overtime
                    and phase == FlightPhase.PATROLLING
                    and assessment.action == FlightAction.CONTINUE
                ):
                    assessment.action = FlightAction.RETURN_TO_HOME
                    assessment.reasons = ["Supervision time limit reached."]
                event = self._apply_safety_action(adapter, phase, assessment, sample)
                if event:
                    # A command the drone did not follow is repeated every tick, reported once.
                    if event["action"] == last_action:
                        event = None
                    else:
                        last_action = event["action"]
                        events.append(event)
                        stop_reason = stop_reason or "; ".join(assessment.reasons)
                    try:
                        phase = adapter.phase
                    except Exception:
                        logger.exception("Drone %s: phase read failed", drone.callsign)

            try:
                with db_transaction(self.conn):
                    if fresh is not None:
                        self.drones.record_telemetry(fresh)
                    self.drones.save_mission_state(mission)
                    if phase == FlightPhase.RETURNING:
                        self.drones.update_drone_status(drone.id, DroneStatus.RETURNING)
                    if event:
                        self._audit(
                            SYSTEM_ACTOR, f"mission.safety.{event['action']}", mission, event
                        )
            except sqlite3.Error:  # e.g. locked database: keep flying it safely, retry next tick
                logger.exception("Mission %s: could not store progress", mission.id)
            if event:
                self._emit_safety_event(mission, drone, event, sample)

        lost = self._recovery_event(phase, last_action, sample)
        if lost:
            events.append(lost)
            stop_reason = "; ".join([*([stop_reason] if stop_reason else []), *lost["reasons"]])
        self._finish(mission, drone, adapter.is_simulated, phase, sample, stop_reason, events)
        if lost:
            self._emit_safety_event(mission, drone, lost, sample)
        return MissionRunResult(mission, phase, adapter.is_simulated, samples, events)

    # ------------------------------------------------------------------ status

    def sync_telemetry(self, property_id: UUID, adapter: DroneAdapter) -> TelemetrySample:
        """Read one telemetry sample from a drone (e.g. while docked) and store it."""
        sample = adapter.read_telemetry()
        drone = self.drones.get_drone(property_id, sample.drone_id)
        if drone is None:
            raise MissionError(
                f"Drone {sample.drone_id} is not registered to property {property_id}."
            )
        with db_transaction(self.conn):
            self.drones.record_telemetry(sample)
        return sample

    def drone_status(
        self, property_id: UUID, drone_id: UUID, now: datetime | None = None
    ) -> DroneStatusReport:
        """Latest telemetry plus the four endurance answers for one drone."""
        prop, drone, _ = self._load(property_id, drone_id)
        telemetry = self.drones.get_latest_telemetry(drone.id)
        mission = self.drones.find_active_mission(prop.id, drone.id)
        assessment = None
        if telemetry is not None:
            assessment = self.validator.assess(
                telemetry,
                drone,
                mission.remaining_waypoints if mission else [],
                mission.speed_mps if mission else prop.schedule.speed_mps,
                prop.boundary,
                now=now or datetime.now(UTC),
            )
        standby: list[UUID] = []
        if assessment and assessment.needs_additional_drone:
            standby = self._standby_drones(
                prop.id, exclude=drone.id, needed_sec=assessment.remaining_mission_sec
            )
        return DroneStatusReport(drone, telemetry, mission, assessment, standby)

    # ------------------------------------------------------------------ internals

    def _load(
        self, property_id: UUID, drone_id: UUID
    ) -> tuple[Property, Drone, list[MonitoringZone]]:
        prop = self.properties.get_property(property_id)
        if prop is None:
            raise MissionError(f"Property {property_id} not found.")
        drone = self.drones.get_drone(prop.id, drone_id)
        if drone is None:
            raise MissionError(f"Drone {drone_id} is not registered to property {property_id}.")
        return prop, drone, self.properties.list_zones(prop.id)

    def _get_mission(self, property_id: UUID, mission_id: UUID) -> PatrolMission:
        mission = self.drones.get_mission(property_id, mission_id)
        if mission is None:
            raise MissionError(f"Mission {mission_id} not found for property {property_id}.")
        return mission

    def _check_and_store(
        self,
        actor: TokenPayload,
        prop: Property,
        drone: Drone,
        mission: PatrolMission,
        telemetry: TelemetrySample | None,
        audit_action: str,
    ) -> SafetyReport:
        safety = self.validator.validate_mission(mission, drone, prop, telemetry)
        mission.safety_approved = safety.approved
        mission.plan_summary["safety"] = safety.to_dict()
        with db_transaction(self.conn):
            self.drones.create_mission(mission)
            self._audit(actor.sub, audit_action, mission, {"safety_approved": safety.approved})
        return safety

    def _recently_covered_zone_ids(self, prop: Property, now: datetime) -> set[UUID]:
        """Zones flown by a completed mission within the property's patrol frequency."""
        cutoff = ensure_utc(now) - timedelta(minutes=prop.schedule.frequency_minutes)
        covered: set[UUID] = set()
        for m in self.drones.list_missions(prop.id, status=MissionStatus.COMPLETED, limit=100):
            if m.ended_at and ensure_utc(m.ended_at) >= cutoff:
                covered.update(m.zone_ids)
        return covered

    def _standby_drones(self, property_id: UUID, exclude: UUID, needed_sec: float) -> list[UUID]:
        ready: list[UUID] = []
        for other in self.drones.list_drones(property_id):
            if other.id == exclude or other.status not in (DroneStatus.IDLE, DroneStatus.CHARGING):
                continue
            tel = self.drones.get_latest_telemetry(other.id)
            usable = (
                self.limits.usable_flight_sec(
                    other.capabilities, tel.battery_pct, tel.est_remaining_sec
                )
                if tel
                else 0.0
            )
            if usable >= needed_sec:
                ready.append(other.id)
        return ready

    def _emit_safety_event(
        self, mission: PatrolMission, drone: Drone, event: dict[str, Any], sample: TelemetrySample
    ) -> None:
        if self.on_safety_event is None:
            return
        try:
            self.on_safety_event(mission, drone, event, sample)
        except Exception:  # alerting problems must never interfere with flight supervision
            logger.exception("Safety event listener failed for mission %s", mission.id)

    @staticmethod
    def _apply_safety_action(
        adapter: DroneAdapter,
        phase: FlightPhase,
        assessment: EnduranceAssessment,
        sample: TelemetrySample,
    ) -> dict[str, Any] | None:
        """Send RTH/land commands required by the deterministic rules. Returns the event."""
        if assessment.action == FlightAction.LAND_IMMEDIATELY:
            command = adapter.land
        elif assessment.action == FlightAction.RETURN_TO_HOME and phase == FlightPhase.PATROLLING:
            command = adapter.return_to_home
        else:
            return None
        try:
            command()
        except Exception:  # retried on the next tick, because the phase does not change
            logger.exception("Command for safety action %s failed", assessment.action)
        logger.warning("Safety action %s: %s", assessment.action, "; ".join(assessment.reasons))
        return {
            "time": sample.time.isoformat(),
            "action": assessment.action.value,
            "reasons": assessment.reasons,
            "battery_pct": sample.battery_pct,
            "lat": sample.lat,
            "lon": sample.lon,
        }

    @staticmethod
    def _recovery_event(
        phase: FlightPhase, last_action: str | None, sample: TelemetrySample
    ) -> dict[str, Any] | None:
        """The flight ended off the dock without a landing command: people must go and look."""
        if phase == FlightPhase.LANDED_AWAY and last_action != FlightAction.LAND_IMMEDIATELY:
            reason = f"Drone landed by itself away from the dock ({sample.battery_pct:.1f}% left)."
        elif phase in (FlightPhase.PATROLLING, FlightPhase.RETURNING):
            reason = "Drone did not confirm reaching its dock; its last known position is recorded."
        else:
            return None
        return {
            "time": sample.time.isoformat(),
            "action": "recovery_needed",
            "reasons": [reason],
            "battery_pct": sample.battery_pct,
            "lat": sample.lat,
            "lon": sample.lon,
        }

    def _finish(
        self,
        mission: PatrolMission,
        drone: Drone,
        simulated: bool,
        phase: FlightPhase,
        sample: TelemetrySample,
        stop_reason: str | None,
        events: list[dict[str, Any]],
    ) -> None:
        all_done = mission.completed_waypoints >= len(mission.waypoints)
        if phase == FlightPhase.LANDED_AWAY:
            mission.status = MissionStatus.INTERRUPTED
            mission.interruption_reason = f"Emergency landing away from dock: {stop_reason}"
            drone_status = DroneStatus.ERROR
        elif all_done and stop_reason is None:
            mission.status = MissionStatus.COMPLETED
            drone_status = DroneStatus.CHARGING
        else:
            mission.status = MissionStatus.INTERRUPTED
            mission.interruption_reason = stop_reason or "Mission ended before all waypoints."
            drone_status = (
                DroneStatus.CHARGING if phase == FlightPhase.DOCKED else DroneStatus.ERROR
            )
        mission.ended_at = sample.time
        mission.plan_summary["execution"] = {
            "simulated": simulated,
            "final_phase": phase.value,
            "waypoints_reached": mission.completed_waypoints,
            "waypoints_total": len(mission.waypoints),
            "final_battery_pct": sample.battery_pct,
            "safety_events": events,
        }
        with db_transaction(self.conn):
            self.drones.save_mission_state(mission)
            self.drones.update_drone_status(drone.id, drone_status)
            self._audit(SYSTEM_ACTOR, f"mission.{mission.status.value}", mission)

    @staticmethod
    def _default_tick_limit(preflight: SafetyReport, tick_sec: float) -> int:
        # Three times the planned duration plus ten minutes is ample for any normal flight.
        return math.ceil((preflight.estimated_duration_sec * 3 + 600) / tick_sec)

    @staticmethod
    def _return_tick_limit(
        sample: TelemetrySample, drone: Drone, speed_mps: float, tick_sec: float
    ) -> int:
        """Twice the direct flight home plus two minutes."""
        home_sec = haversine_m(sample.lat, sample.lon, drone.home_lat, drone.home_lon) / speed_mps
        return math.ceil((home_sec * 2 + 120) / tick_sec)

    def _audit(
        self,
        actor_id: str,
        action: str,
        mission: PatrolMission,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.audit.log(
            AuditRecord(
                actor_id=actor_id,
                action=action,
                resource_type="patrol_mission",
                resource_id=str(mission.id),
                property_id=str(mission.property_id),
                details=details or {},
            )
        )
