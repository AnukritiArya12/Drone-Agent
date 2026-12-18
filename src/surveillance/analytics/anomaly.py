"""Evidence-backed 5-class behavioral anomaly detection and classification."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from surveillance.analytics.baseline import BaselineEngine
from surveillance.core.timeutil import to_local
from surveillance.db.repositories.event_repo import EventRepository
from surveillance.db.repositories.property_repo import PropertyRepository
from surveillance.schemas.property import MonitoringZone, ZoneType
from surveillance.schemas.vision import (
    ActivityClassification,
    ActivityEvent,
    ActivityType,
    ClassificationLabel,
)
from surveillance.storage.vector_store import BaseVectorStore, VectorDocument


class IndicatorCategory(StrEnum):
    """Independent kinds of evidence. Indicators in the same category corroborate nothing new."""

    LOCATION = "location"  # restricted zone, forbidden class in zone
    TIME = "time"  # quiet hours
    DURATION = "duration"  # max dwell exceeded, loitering
    HISTORY = "history"  # deviation from statistical baseline


@dataclass(frozen=True)
class Indicator:
    category: IndicatorCategory
    weight: int
    description: str


@dataclass(frozen=True)
class ClassificationPolicy:
    """Tunable thresholds for mapping indicators to labels (no values hardcoded in logic).

    Within a category only the strongest indicator counts, so one fact (for example
    "a person in a restricted zone where people are forbidden") is never counted twice.
    """

    min_confidence: float = 0.45
    dwell_z_threshold: float = 2.0
    min_baseline_samples: int = 3
    restricted_zone_weight: int = 2
    forbidden_class_weight: int = 2
    quiet_hours_weight: int = 1
    max_dwell_weight: int = 1
    loitering_weight: int = 1
    baseline_deviation_weight: int = 1
    # SUSPICIOUS requires multiple independent concerning indicators.
    suspicious_min_categories: int = 2
    suspicious_min_points: int = 2
    # DANGEROUS requires strong, corroborated, high-confidence evidence.
    dangerous_min_categories: int = 3
    dangerous_min_points: int = 4
    dangerous_min_confidence: float = 0.75


class AnomalyClassifier:
    """Classifies ActivityEvents into NORMAL, UNUSUAL, SUSPICIOUS, UNKNOWN, or DANGEROUS.

    Enforces the core safety and fairness rules:
    - Low-confidence detections become UNKNOWN (never auto-classified as SUSPICIOUS/DANGEROUS).
    - A new or first-time vehicle is not a threat by itself; only configured rules and
      historical deviations add evidence.
    - A single concerning indicator yields at most UNUSUAL.
    - DANGEROUS needs several independent indicators and high detection confidence.
    - Every classification includes an explanation, supporting factors, and confidence.
    - Time rules (quiet hours) and baselines use the property's local timezone.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        vector_store: BaseVectorStore | None = None,
        policy: ClassificationPolicy | None = None,
    ) -> None:
        self.conn = conn
        self.event_repo = EventRepository(conn)
        self.prop_repo = PropertyRepository(conn)
        self.baseline_engine = BaselineEngine(conn)
        self.vector_store = vector_store
        self.policy = policy or ClassificationPolicy()

    def classify_event(self, event: ActivityEvent) -> ActivityClassification:
        """Evaluate an ActivityEvent against zone rules and historical baselines."""
        prop = self.prop_repo.get_property(event.property_id)
        zone = self.prop_repo.get_zone(event.property_id, event.zone_id)
        if prop is None or zone is None:
            raise ValueError(f"Zone {event.zone_id} not found for property {event.property_id}")

        local_start = to_local(event.start_time, prop.timezone)
        factors: dict[str, Any] = {
            "zone_name": zone.name,
            "zone_type": zone.zone_type.value,
            "object_class": event.object_class,
            "activity_type": event.activity_type.value,
            "duration_sec": event.duration_sec,
            "local_start_time": local_start.isoformat(),
            "property_timezone": prop.timezone,
            "evidence_media_ids": [str(m) for m in event.evidence_media_ids],
        }

        if event.confidence < self.policy.min_confidence:
            factors.update({"reason": "low_confidence", "event_confidence": event.confidence})
            cls = ActivityClassification(
                activity_event_id=event.id,
                classification=ClassificationLabel.UNKNOWN,
                confidence=event.confidence,
                explanation=(
                    f"Insufficient model confidence ({event.confidence:.2f} < "
                    f"{self.policy.min_confidence:.2f}) for {event.object_class} "
                    f"{event.activity_type.value} in zone '{zone.name}'."
                ),
                supporting_factors=factors,
            )
            return self._persist_and_index(event, zone, cls)

        indicators = self._collect_indicators(event, zone, local_start.hour, factors)
        label, points, categories = self._label_for(indicators, event.confidence)

        factors["indicators"] = [
            {"category": i.category.value, "weight": i.weight, "description": i.description}
            for i in indicators
        ]
        factors["severity_points"] = points
        factors["independent_categories"] = sorted(c.value for c in categories)

        explanation = (
            "; ".join(i.description for i in indicators)
            if indicators
            else (
                f"Expected {event.object_class} {event.activity_type.value} "
                f"activity in '{zone.name}'."
            )
        )
        cls = ActivityClassification(
            activity_event_id=event.id,
            classification=label,
            confidence=round(event.confidence, 3),
            explanation=explanation,
            supporting_factors=factors,
        )
        return self._persist_and_index(event, zone, cls)

    def _collect_indicators(
        self,
        event: ActivityEvent,
        zone: MonitoringZone,
        local_hour: int,
        factors: dict[str, Any],
    ) -> list[Indicator]:
        p = self.policy
        rules = zone.rules_config or {}
        found: list[Indicator] = []

        if zone.zone_type == ZoneType.RESTRICTED:
            found.append(
                Indicator(
                    IndicatorCategory.LOCATION,
                    p.restricted_zone_weight,
                    f"Activity inside restricted zone '{zone.name}'",
                )
            )
        if event.object_class in rules.get("forbidden_classes", []):
            found.append(
                Indicator(
                    IndicatorCategory.LOCATION,
                    p.forbidden_class_weight,
                    f"Object class '{event.object_class}' is restricted in '{zone.name}'",
                )
            )

        quiet = rules.get("quiet_hours")
        if isinstance(quiet, list) and len(quiet) == 2:
            start_h, end_h = int(quiet[0]), int(quiet[1])
            in_quiet = (
                (local_hour >= start_h or local_hour < end_h)
                if start_h > end_h
                else (start_h <= local_hour < end_h)
            )
            if in_quiet:
                found.append(
                    Indicator(
                        IndicatorCategory.TIME,
                        p.quiet_hours_weight,
                        f"Observed during configured quiet hours "
                        f"({start_h:02d}:00-{end_h:02d}:00 local)",
                    )
                )

        max_dwell = rules.get("max_dwell_sec")
        if max_dwell is not None and event.duration_sec > float(max_dwell):
            found.append(
                Indicator(
                    IndicatorCategory.DURATION,
                    p.max_dwell_weight,
                    f"Duration {event.duration_sec:.1f}s exceeds max_dwell_sec "
                    f"({float(max_dwell):.1f}s)",
                )
            )
        if event.activity_type == ActivityType.LOITERING:
            found.append(
                Indicator(
                    IndicatorCategory.DURATION,
                    p.loitering_weight,
                    f"Prolonged stationary/loitering behavior ({event.duration_sec:.1f}s)",
                )
            )

        baseline = self.baseline_engine.get_baseline(
            property_id=event.property_id,
            zone_id=event.zone_id,
            hour_of_day=local_hour,
            object_class=event.object_class,
        )
        if baseline and baseline.sample_size >= p.min_baseline_samples:
            z_dwell = (event.duration_sec - baseline.mean_dwell_sec) / max(
                baseline.std_dwell_sec, 1.0
            )
            factors["baseline_mean_dwell_sec"] = baseline.mean_dwell_sec
            factors["baseline_sample_size"] = baseline.sample_size
            factors["dwell_z_score"] = round(z_dwell, 2)
            if z_dwell >= p.dwell_z_threshold:
                found.append(
                    Indicator(
                        IndicatorCategory.HISTORY,
                        p.baseline_deviation_weight,
                        f"Dwell duration ({event.duration_sec:.1f}s) deviates from baseline "
                        f"({baseline.mean_dwell_sec:.1f}s, z={z_dwell:.2f})",
                    )
                )
        else:
            factors["baseline"] = "insufficient_history"
        return found

    def _label_for(
        self, indicators: list[Indicator], confidence: float
    ) -> tuple[ClassificationLabel, int, set[IndicatorCategory]]:
        strongest: dict[IndicatorCategory, int] = {}
        for ind in indicators:
            strongest[ind.category] = max(strongest.get(ind.category, 0), ind.weight)
        categories = set(strongest)
        points = sum(strongest.values())
        p = self.policy

        if (
            len(categories) >= p.dangerous_min_categories
            and points >= p.dangerous_min_points
            and confidence >= p.dangerous_min_confidence
        ):
            label = ClassificationLabel.DANGEROUS
        elif len(categories) >= p.suspicious_min_categories and points >= p.suspicious_min_points:
            label = ClassificationLabel.SUSPICIOUS
        elif categories:
            label = ClassificationLabel.UNUSUAL
        else:
            label = ClassificationLabel.NORMAL
        return label, points, categories

    def verify_classification(
        self,
        classification_id: UUID,
        verified_by: str,
        override_label: ClassificationLabel | None = None,
    ) -> None:
        """Record human verification and optional classification override."""
        self.conn.execute(
            """
            UPDATE activity_classifications
            SET human_verified = 1,
                verified_by = ?,
                human_override_label = COALESCE(?, human_override_label)
            WHERE id = ?
            """,
            (
                verified_by,
                override_label.value if override_label else None,
                str(classification_id),
            ),
        )

    def _persist_and_index(
        self,
        event: ActivityEvent,
        zone: MonitoringZone,
        cls: ActivityClassification,
    ) -> ActivityClassification:
        self.event_repo.add_classification(cls)
        if self.vector_store is not None:
            narrative = (
                f"[{cls.classification.value}] {event.object_class} {event.activity_type.value} "
                f"in zone {zone.name} for {event.duration_sec:.1f}s. {cls.explanation}"
            )
            self.vector_store.upsert(
                VectorDocument(
                    doc_id=f"cls-{cls.id}",
                    property_id=event.property_id,
                    zone_id=event.zone_id,
                    timestamp_epoch=int(event.start_time.timestamp()),
                    text=narrative,
                    metadata={
                        "classification": cls.classification.value,
                        "object_class": event.object_class,
                        "activity_type": event.activity_type.value,
                        "zone_name": zone.name,
                    },
                )
            )
        return cls
