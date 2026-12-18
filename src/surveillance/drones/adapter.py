"""Drone adapter interface: the only path through which the system commands a drone.

Adapters expose *high-level, manufacturer-approved* operations only (upload a mission,
start it, return to home, land). They never expose raw attitude/motor control, and the
drone's own flight controller keeps its built-in failsafes (geofence, low-battery RTH,
link-loss RTH) regardless of what this software does.

Implemented adapters:
- ``SimulatedDroneAdapter`` (simulator.py) for development and tests.

Not implemented yet: no real hardware adapter exists. A real adapter (for example over
MAVLink/MAVSDK or a manufacturer SDK) must implement this interface and be validated
against the vendor's documentation before any physical flight.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum

from surveillance.schemas.drone import PatrolMission, TelemetrySample


class FlightPhase(StrEnum):
    DOCKED = "docked"
    PATROLLING = "patrolling"
    RETURNING = "returning"
    LANDED_AWAY = "landed_away"  # emergency/forced landing away from the dock


class DroneAdapter(ABC):
    """Abstract, high-level drone control and telemetry interface."""

    @property
    @abstractmethod
    def is_simulated(self) -> bool:
        """True for simulators, so results can never be mistaken for real flights."""

    @property
    @abstractmethod
    def phase(self) -> FlightPhase:
        """Current flight phase as reported by the drone."""

    @property
    @abstractmethod
    def waypoints_reached(self) -> int:
        """Number of mission waypoints reached so far in the uploaded mission."""

    @abstractmethod
    def read_telemetry(self) -> TelemetrySample:
        """Return the latest telemetry sample from the flight controller."""

    @abstractmethod
    def upload_mission(self, mission: PatrolMission) -> None:
        """Upload the mission's remaining waypoints, altitude, and speed."""

    @abstractmethod
    def start_mission(self) -> None:
        """Take off and fly the uploaded mission."""

    @abstractmethod
    def return_to_home(self) -> None:
        """Abandon remaining waypoints and fly back to the dock."""

    @abstractmethod
    def land(self) -> None:
        """Perform a controlled landing at the current position."""

    @abstractmethod
    def wait(self, seconds: float) -> None:
        """Wait for the next telemetry interval (real drones) or advance time (simulator)."""
