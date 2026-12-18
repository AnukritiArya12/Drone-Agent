"""Drone operations: patrol planning, deterministic flight safety, adapters, and missions.

Everything in this package is deterministic. LLM agents can read status and propose
plans through the agent tools, but flight commands only ever come from these rules
and from humans approving missions.
"""

from surveillance.drones.adapter import DroneAdapter, FlightPhase
from surveillance.drones.limits import FlightLimits
from surveillance.drones.mission_service import (
    MissionError,
    MissionRunResult,
    PatrolMissionService,
    PlannedMission,
)
from surveillance.drones.planner import CoverageMode, PatrolPlan, PatrolPlanner, PlanningPolicy
from surveillance.drones.safety import (
    EnduranceAssessment,
    FlightAction,
    SafetyReport,
    SafetyValidator,
)
from surveillance.drones.simulator import SimulatedDroneAdapter

__all__ = [
    "CoverageMode",
    "DroneAdapter",
    "EnduranceAssessment",
    "FlightAction",
    "FlightLimits",
    "FlightPhase",
    "MissionError",
    "MissionRunResult",
    "PatrolMissionService",
    "PatrolPlan",
    "PatrolPlanner",
    "PlannedMission",
    "PlanningPolicy",
    "SafetyReport",
    "SafetyValidator",
    "SimulatedDroneAdapter",
]
