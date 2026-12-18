"""Historical baseline builder for daily, weekly, and monthly activity windows."""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

from surveillance.core.timeutil import to_local
from surveillance.db.repositories.event_repo import EventRepository
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.schemas.vision import HistoricalBaseline


class BaselineEngine:
    """Computes and queries statistical baselines per property, zone, hour, and object class.

    Hours are the property's *local* hour of day, so a baseline for 09:00 means 09:00 on site.
    Days inside the window with no matching events count as zero, so ``mean_count`` is the
    average per day across the whole window rather than across active days only.
    """

    WINDOW_DAYS = {
        "daily": 1,
        "weekly": 7,
        "monthly": 30,
    }

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.event_repo = EventRepository(conn)
        self.prop_repo = PropertyRepository(conn)

    def rebuild_baselines(
        self,
        property_id: UUID,
        window_type: str = "weekly",
        reference_time: datetime | None = None,
    ) -> list[HistoricalBaseline]:
        """Aggregate activity_events over the configured window into HistoricalBaseline rows."""
        if window_type not in self.WINDOW_DAYS:
            raise ValueError(f"Unsupported window_type: {window_type}")

        prop = self.prop_repo.get_property(property_id)
        if prop is None:
            raise ValueError(f"Property {property_id} not found.")

        window_days = self.WINDOW_DAYS[window_type]
        ref = reference_time or datetime.now(UTC)
        start = ref - timedelta(days=window_days)
        events = self.event_repo.query_activity_events(
            property_id=property_id,
            start_time=start,
            end_time=ref,
        )

        # Group by (zone_id, hour_of_day, object_class)
        # Track per-day counts and dwell durations
        grouped_durations: dict[tuple[UUID, int, str], list[float]] = defaultdict(list)
        day_counts: dict[tuple[UUID, int, str], dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )

        for evt in events:
            local_start = to_local(evt.start_time, prop.timezone)
            key = (evt.zone_id, local_start.hour, evt.object_class)
            grouped_durations[key].append(evt.duration_sec)
            day_counts[key][local_start.strftime("%Y-%m-%d")] += 1

        saved: list[HistoricalBaseline] = []
        for (zone_id, hour, obj_class), durations in grouped_durations.items():
            counts = list(day_counts[(zone_id, hour, obj_class)].values())
            counts += [0] * max(0, window_days - len(counts))
            mean_count = sum(counts) / len(counts)
            std_count = self._std(counts, mean_count)

            mean_dwell = sum(durations) / len(durations)
            std_dwell = self._std(durations, mean_dwell)

            baseline = HistoricalBaseline(
                property_id=property_id,
                zone_id=zone_id,
                window_type=window_type,
                hour_of_day=hour,
                object_class=obj_class,
                mean_count=round(mean_count, 3),
                std_count=round(std_count, 3),
                mean_dwell_sec=round(mean_dwell, 3),
                std_dwell_sec=round(std_dwell, 3),
                sample_size=len(durations),
                updated_at=ref,
            )
            self.event_repo.upsert_baseline(baseline)
            saved.append(baseline)
        return saved

    def get_baseline(
        self,
        property_id: UUID,
        zone_id: UUID,
        hour_of_day: int,
        object_class: str,
        window_type: str = "weekly",
    ) -> HistoricalBaseline | None:
        """Fetch the stored baseline for a zone, property-local hour, and object class."""
        row = self.conn.execute(
            """
            SELECT * FROM historical_baselines
            WHERE property_id = ? AND zone_id = ? AND window_type = ?
              AND hour_of_day = ? AND object_class = ?
            LIMIT 1
            """,
            (str(property_id), str(zone_id), window_type, hour_of_day, object_class),
        ).fetchone()
        if not row:
            return None
        return HistoricalBaseline(
            id=UUID(row["id"]),
            property_id=UUID(row["property_id"]),
            zone_id=UUID(row["zone_id"]),
            window_type=row["window_type"],
            hour_of_day=row["hour_of_day"],
            day_of_week=row["day_of_week"],
            object_class=row["object_class"],
            mean_count=row["mean_count"],
            std_count=row["std_count"],
            mean_dwell_sec=row["mean_dwell_sec"],
            std_dwell_sec=row["std_dwell_sec"],
            sample_size=row["sample_size"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _std(values: list[float] | list[int], mean: float) -> float:
        if len(values) < 2:
            return 0.0
        var = sum((v - mean) ** 2 for v in values) / len(values)
        return math.sqrt(var)
