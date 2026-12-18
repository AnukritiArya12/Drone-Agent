"""Hard operational flight limits shared by the planner and the safety validator."""

from __future__ import annotations

from dataclasses import dataclass

from surveillance.config import Settings, get_settings
from surveillance.schemas.drone import DroneCapabilities


@dataclass(frozen=True)
class FlightLimits:
    """Site-wide limits applied on top of each drone's manufacturer capabilities.

    The effective limit is always the stricter of the regulatory/site limit and the
    drone's own capability, so neither can be bypassed by configuration of the other.
    """

    regulatory_max_altitude_m: float = 120.0
    min_flight_altitude_m: float = 10.0
    # Seconds of flight kept in reserve for descent, landing, and docking.
    landing_reserve_sec: float = 60.0

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> FlightLimits:
        s = settings or get_settings()
        return cls(
            regulatory_max_altitude_m=s.regulatory_max_altitude_m,
            min_flight_altitude_m=s.min_flight_altitude_m,
            landing_reserve_sec=s.landing_reserve_sec,
        )

    def max_altitude_for(self, caps: DroneCapabilities) -> float:
        return min(self.regulatory_max_altitude_m, caps.max_altitude_m)

    def reserve_sec_for(self, caps: DroneCapabilities) -> float:
        """Flight time that must remain unused: RTH battery reserve plus landing reserve."""
        return (
            caps.max_flight_time_sec * caps.min_rth_battery_pct / 100.0 + self.landing_reserve_sec
        )

    def usable_flight_sec(
        self, caps: DroneCapabilities, battery_pct: float, est_remaining_sec: float | None = None
    ) -> float:
        """Flight time available for patrolling, including the return leg.

        Uses the more conservative of the battery percentage and the flight controller's own
        remaining-time estimate (which accounts for wind, payload, and battery health).
        """
        available = caps.max_flight_time_sec * battery_pct / 100.0
        if est_remaining_sec is not None:
            available = min(available, est_remaining_sec)
        return max(0.0, available - self.reserve_sec_for(caps))
