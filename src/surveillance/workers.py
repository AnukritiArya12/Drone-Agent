"""Background runtime: live drone adapters, mission execution threads, alert escalation.

Each worker opens its own SQLite connection (connections are never shared across threads
here), so the API stays responsive while missions fly.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from surveillance.alerts.policy import AlertPolicy
from surveillance.alerts.service import AlertService
from surveillance.config import Settings
from surveillance.db.session import get_connection
from surveillance.drones.adapter import DroneAdapter, FlightPhase
from surveillance.drones.limits import FlightLimits
from surveillance.drones.mission_service import MissionError, PatrolMissionService
from surveillance.drones.simulator import SimulatedDroneAdapter
from surveillance.notifications.channels import channels_from_settings
from surveillance.notifications.dispatcher import NotificationDispatcher
from surveillance.schemas.drone import Drone, DroneStatus

logger = logging.getLogger(__name__)

AdapterFactory = Callable[[Drone], DroneAdapter]
DOCKED_STATUSES = frozenset({DroneStatus.IDLE, DroneStatus.CHARGING})


def build_alert_service(conn: sqlite3.Connection, settings: Settings) -> AlertService:
    dispatcher = NotificationDispatcher(
        conn, channels_from_settings(settings), settings.dashboard_base_url
    )
    return AlertService(conn, dispatcher=dispatcher, policy=AlertPolicy())


def build_mission_service(conn: sqlite3.Connection, settings: Settings) -> PatrolMissionService:
    alerts = build_alert_service(conn, settings)
    return PatrolMissionService(
        conn,
        limits=FlightLimits.from_settings(settings),
        telemetry_interval_sec=settings.telemetry_interval_sec,
        on_safety_event=alerts.raise_drone_safety_alert,
    )


class DroneFleet:
    """One long-lived adapter per drone, created by the factory for its ``adapter_type``.

    Only the ``simulated`` adapter type exists. A drone with any other type is rejected
    rather than silently simulated.
    """

    def __init__(self, factories: dict[str, AdapterFactory]) -> None:
        self._factories = dict(factories)
        self._adapters: dict[UUID, DroneAdapter] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> DroneFleet:
        return cls(
            {
                "simulated": lambda drone: SimulatedDroneAdapter(
                    drone, realtime_speedup=settings.simulator_speedup
                )
            }
        )

    def adapter_for(self, drone: Drone) -> DroneAdapter:
        with self._lock:
            if drone.id not in self._adapters:
                factory = self._factories.get(drone.adapter_type)
                if factory is None:
                    raise MissionError(
                        f"No adapter available for drone type '{drone.adapter_type}'. "
                        "Only simulated drones are supported in this build."
                    )
                self._adapters[drone.id] = factory(drone)
            return self._adapters[drone.id]

    def sync_telemetry(self, service: PatrolMissionService, drone: Drone) -> None:
        """Record a fresh sample for a drone that is on its dock (charging continues).

        Only drones whose stored status says they are docked are synced. A drone that is
        in ERROR/OFFLINE (e.g. after an emergency landing in the field) keeps its last real
        telemetry; a fresh adapter must never overwrite that with an invented docked state.
        """
        if drone.status not in DOCKED_STATUSES:
            return
        adapter = self.adapter_for(drone)
        if adapter.phase != FlightPhase.DOCKED:
            return
        if isinstance(adapter, SimulatedDroneAdapter):
            adapter.catch_up_to(datetime.now(UTC))
        service.sync_telemetry(drone.property_id, adapter)


class MissionRunner:
    """Runs approved missions on background threads, one mission per drone at a time."""

    def __init__(self, settings: Settings, fleet: DroneFleet, run_inline: bool = False) -> None:
        self.settings = settings
        self.fleet = fleet
        self.run_inline = run_inline  # tests: run synchronously in the caller's thread
        self._running: dict[UUID, UUID] = {}  # drone_id -> mission_id
        self._lock = threading.Lock()

    def is_flying(self, drone_id: UUID) -> bool:
        with self._lock:
            return drone_id in self._running

    def running_missions(self) -> set[UUID]:
        with self._lock:
            return set(self._running.values())

    def start(self, drone: Drone, mission_id: UUID) -> None:
        adapter = self.fleet.adapter_for(drone)
        with self._lock:
            if drone.id in self._running:
                raise MissionError(f"Drone {drone.callsign} is already flying a mission.")
            self._running[drone.id] = mission_id
        if self.run_inline:
            self._run(drone, mission_id, adapter)
        else:
            threading.Thread(
                target=self._run,
                args=(drone, mission_id, adapter),
                daemon=True,
                name=f"mission-{mission_id}",
            ).start()

    def _run(self, drone: Drone, mission_id: UUID, adapter: DroneAdapter) -> None:
        conn = get_connection(self.settings.database_url)
        try:
            service = build_mission_service(conn, self.settings)
            result = service.run_mission(drone.property_id, mission_id, adapter)
            logger.info("Mission %s finished: %s", mission_id, result.mission.status)
        except Exception:
            logger.exception("Mission %s failed to run", mission_id)
        finally:
            with self._lock:
                self._running.pop(drone.id, None)
            conn.close()


class EscalationWorker:
    """Periodically escalates alerts that nobody acknowledged in time."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="alert-escalation")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def run_once(self) -> int:
        conn = get_connection(self.settings.database_url)
        try:
            return len(build_alert_service(conn, self.settings).run_auto_escalation())
        finally:
            conn.close()

    def _loop(self) -> None:
        while not self._stop.wait(self.settings.escalation_check_interval_sec):
            try:
                count = self.run_once()
                if count:
                    logger.info("Escalated %d unacknowledged alert(s)", count)
            except Exception:
                logger.exception("Alert escalation check failed")
