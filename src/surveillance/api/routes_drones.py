"""Drone status, telemetry, and the human-controlled mission lifecycle."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from surveillance.api.deps import (
    CONTROL_ROLES,
    READ_ROLES,
    Actor,
    Db,
    RuntimeDep,
    authorize,
    mission_service,
)
from surveillance.db.repositories import DroneRepository
from surveillance.drones.mission_service import MissionError, PlannedMission
from surveillance.schemas.drone import Drone, MissionStatus, TriggerType

router = APIRouter(prefix="/properties/{property_id}", tags=["drones & missions"])


def _drone(conn: Db, property_id: UUID, drone_id: UUID) -> Drone:
    drone = DroneRepository(conn).get_drone(property_id, drone_id)
    if drone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Drone not found.")
    return drone


def _planned_json(planned: PlannedMission) -> dict:
    return {
        "mission": planned.mission.model_dump(mode="json"),
        "safety": planned.safety.to_dict(),
        # Every mission needs a human approval; a plan that failed safety checks cannot get one.
        "can_be_approved": planned.safety.approved,
    }


# ---------------------------------------------------------------------- drones


@router.get("/drones")
def list_drones(property_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep) -> list[dict]:
    """Each drone with latest telemetry and the four endurance answers."""
    authorize(actor, property_id, READ_ROLES)
    service = mission_service(conn, runtime)
    reports = []
    for drone in DroneRepository(conn).list_drones(property_id):
        if not runtime.runner.is_flying(drone.id):
            try:
                runtime.fleet.sync_telemetry(service, drone)
            except MissionError:
                pass  # unsupported adapter type: report stored telemetry only
        report = service.drone_status(property_id, drone.id).to_dict()
        report["flying"] = runtime.runner.is_flying(drone.id)
        reports.append(report)
    return reports


@router.get("/drones/{drone_id}/telemetry")
def drone_telemetry(
    property_id: UUID,
    drone_id: UUID,
    actor: Actor,
    conn: Db,
    mission_id: UUID | None = None,
    limit: int = Query(default=600, ge=1, le=7200),
) -> list[dict]:
    authorize(actor, property_id, READ_ROLES)
    drone = _drone(conn, property_id, drone_id)
    repo = DroneRepository(conn)
    if mission_id is not None:
        mission = repo.get_mission(property_id, mission_id)
        if mission is None or mission.drone_id != drone.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Mission not found for this drone.")
        samples = repo.list_mission_telemetry(mission_id, limit)
    else:
        latest = repo.get_latest_telemetry(drone.id)
        samples = [latest] if latest else []
    return [s.model_dump(mode="json") for s in samples]


# ---------------------------------------------------------------------- missions


class PlanRequest(BaseModel):
    drone_id: UUID
    trigger_type: TriggerType = TriggerType.SCHEDULED
    zone_ids: list[UUID] | None = None


class AbortRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class ResumeRequest(BaseModel):
    drone_id: UUID | None = None


@router.get("/missions")
def list_missions(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
    mission_status: Annotated[MissionStatus | None, Query(alias="status")] = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    authorize(actor, property_id, READ_ROLES)
    running = runtime.runner.running_missions()
    return [
        {
            **m.model_dump(mode="json", exclude={"waypoints"}),
            "waypoint_count": len(m.waypoints),
            "running": m.id in running,
        }
        for m in DroneRepository(conn).list_missions(
            property_id, status=mission_status, limit=limit
        )
    ]


@router.get("/missions/{mission_id}")
def get_mission(
    property_id: UUID, mission_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep
) -> dict:
    authorize(actor, property_id, READ_ROLES)
    repo = DroneRepository(conn)
    mission = repo.get_mission(property_id, mission_id)
    if mission is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mission not found.")
    track = repo.list_mission_telemetry(mission_id)
    return {
        **mission.model_dump(mode="json"),
        "running": mission_id in runtime.runner.running_missions(),
        "track": [
            {
                "time": s.time.isoformat(),
                "lat": s.lat,
                "lon": s.lon,
                "battery_pct": s.battery_pct,
                "altitude_m": s.altitude_m,
            }
            for s in track
        ],
    }


@router.post("/missions", status_code=status.HTTP_201_CREATED)
def plan_mission(
    property_id: UUID, body: PlanRequest, actor: Actor, conn: Db, runtime: RuntimeDep
) -> dict:
    """Plan and safety-check a mission. It is stored as PLANNED until a human approves it."""
    authorize(actor, property_id, CONTROL_ROLES)
    service = mission_service(conn, runtime)
    drone = _drone(conn, property_id, body.drone_id)
    if not runtime.runner.is_flying(drone.id):
        runtime.fleet.sync_telemetry(service, drone)
    planned = service.plan_mission(actor, property_id, drone.id, body.trigger_type, body.zone_ids)
    return _planned_json(planned)


@router.post("/missions/{mission_id}/approve")
def approve_mission(
    property_id: UUID, mission_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep
) -> dict:
    mission = mission_service(conn, runtime).approve_mission(actor, property_id, mission_id)
    return mission.model_dump(mode="json")


@router.post("/missions/{mission_id}/abort")
def abort_mission(
    property_id: UUID,
    mission_id: UUID,
    body: AbortRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    mission = mission_service(conn, runtime).abort_mission(
        actor, property_id, mission_id, body.reason
    )
    return mission.model_dump(mode="json")


@router.post("/missions/{mission_id}/resume", status_code=status.HTTP_201_CREATED)
def resume_mission(
    property_id: UUID,
    mission_id: UUID,
    body: ResumeRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    """Create a recovery mission for the unvisited waypoints (needs its own approval)."""
    authorize(actor, property_id, CONTROL_ROLES)
    service = mission_service(conn, runtime)
    original = DroneRepository(conn).get_mission(property_id, mission_id)
    drone_id = body.drone_id or (original.drone_id if original else None)
    if drone_id is not None and not runtime.runner.is_flying(drone_id):
        runtime.fleet.sync_telemetry(service, _drone(conn, property_id, drone_id))
    return _planned_json(service.resume_mission(actor, property_id, mission_id, body.drone_id))


@router.post("/missions/{mission_id}/start", status_code=status.HTTP_202_ACCEPTED)
def start_mission(
    property_id: UUID, mission_id: UUID, actor: Actor, conn: Db, runtime: RuntimeDep
) -> dict:
    """Launch an APPROVED mission on a background worker (simulated drones only)."""
    authorize(actor, property_id, CONTROL_ROLES)
    mission = DroneRepository(conn).get_mission(property_id, mission_id)
    if mission is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mission not found.")
    if mission.status != MissionStatus.APPROVED:
        raise MissionError(f"Mission must be approved before flight (status: {mission.status}).")
    drone = _drone(conn, property_id, mission.drone_id)
    runtime.runner.start(drone, mission_id)
    return {
        "mission_id": str(mission_id),
        "status": "started",
        "simulated": drone.adapter_type == "simulated",
    }
