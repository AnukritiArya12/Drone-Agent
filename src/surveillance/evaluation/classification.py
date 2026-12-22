"""Classification suite: labelled scenarios and rule invariants on the real event pipeline.

The expected labels were written from the label definitions and fairness rules. The suite
shows that the rules do what they promise. It is not a measure of accuracy on real footage,
which needs events labelled by people at a real site.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from typing import Any

from surveillance.analytics.anomaly import (
    AnomalyClassifier,
    ClassificationPolicy,
    Indicator,
    IndicatorCategory,
)
from surveillance.db.repositories import EventRepository, PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.evaluation.demo_site import IST, TZ, _box
from surveillance.evaluation.results import Check, SuiteResult
from surveillance.processing import ActivityProcessor
from surveillance.schemas import (
    ActivityEvent,
    ActivityType,
    AlertPriority,
    ClassificationLabel,
    HistoricalBaseline,
    MonitoringZone,
    Property,
    ZoneType,
)

L, A, Z = ClassificationLabel, ActivityType, ZoneType
HIGH, MEDIUM, LOW = AlertPriority.HIGH, AlertPriority.MEDIUM, AlertPriority.LOW
SEVERITY = [L.NORMAL, L.UNUSUAL, L.SUSPICIOUS, L.DANGEROUS]
QUIET = {"quiet_hours": [22, 6]}


@dataclass(frozen=True)
class Scenario:
    name: str
    zone: ZoneType
    obj: str
    activity: ActivityType
    at: str  # property-local HH:MM
    seconds: float
    expected: ClassificationLabel
    alert: AlertPriority | None
    rules: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.9
    history: tuple[float, float] | None = None  # usual dwell for this hour: mean, std
    known_gap: str | None = None


SCENARIOS = [
    Scenario("van passes the gate at noon", Z.ENTRY_EXIT, "truck", A.TRANSIT, "12:00", 20,
             L.NORMAL, None, QUIET),
    Scenario("first-time car, no history", Z.GENERAL, "car", A.TRANSIT, "15:00", 20,
             L.NORMAL, None),
    Scenario("animal at night, no quiet hours set", Z.GENERAL, "animal", A.TRANSIT, "02:00", 20,
             L.NORMAL, None),
    Scenario("usual dwell time", Z.PARKING, "car", A.STATIONARY, "09:00", 310,
             L.NORMAL, None, history=(300, 40)),
    Scenario("quiet hours not started (21:59)", Z.PARKING, "person", A.TRANSIT, "21:59", 20,
             L.NORMAL, None, QUIET),
    Scenario("quiet hours start (22:00)", Z.PARKING, "person", A.TRANSIT, "22:00", 20,
             L.UNUSUAL, LOW, QUIET),
    Scenario("quiet hours last minute (05:59)", Z.PARKING, "person", A.TRANSIT, "05:59", 20,
             L.UNUSUAL, LOW, QUIET),
    Scenario("quiet hours over (06:00)", Z.PARKING, "person", A.TRANSIT, "06:00", 20,
             L.NORMAL, None, QUIET),
    Scenario("person in restricted zone by day", Z.RESTRICTED, "person", A.TRANSIT, "11:00", 20,
             L.UNUSUAL, LOW, QUIET),
    Scenario("parked past the limit", Z.PARKING, "car", A.STATIONARY, "14:00", 700,
             L.UNUSUAL, LOW, {"max_dwell_sec": 600}),
    Scenario("forbidden class by day", Z.GENERAL, "car", A.TRANSIT, "13:00", 20,
             L.UNUSUAL, LOW, {"forbidden_classes": ["car"]}),
    Scenario("restricted and forbidden is one location fact", Z.RESTRICTED, "person", A.TRANSIT,
             "13:00", 20, L.UNUSUAL, LOW, {"forbidden_classes": ["person"]}),
    Scenario("much longer than usual", Z.PARKING, "car", A.STATIONARY, "09:00", 900,
             L.UNUSUAL, LOW, history=(300, 40)),
    Scenario("person in restricted zone at night", Z.RESTRICTED, "person", A.TRANSIT, "23:30", 20,
             L.SUSPICIOUS, MEDIUM, QUIET),
    Scenario("loitering by a sensitive zone at night", Z.SENSITIVE, "person", A.LOITERING,
             "01:00", 200, L.SUSPICIOUS, MEDIUM, QUIET),
    Scenario("loitering in restricted zone at night", Z.RESTRICTED, "person", A.LOITERING,
             "23:30", 300, L.DANGEROUS, HIGH, QUIET),
    Scenario("same, but only 0.70 confident", Z.RESTRICTED, "person", A.LOITERING,
             "23:30", 300, L.SUSPICIOUS, MEDIUM, QUIET, confidence=0.70),
    Scenario("same, but only 0.40 confident", Z.RESTRICTED, "person", A.LOITERING,
             "23:30", 300, L.UNKNOWN, LOW, QUIET, confidence=0.40),
    Scenario("uncertain detection in a general zone", Z.GENERAL, "person", A.LOITERING,
             "23:30", 300, L.UNKNOWN, None, QUIET, confidence=0.40),
    Scenario("3 s longer than a very regular 10 s", Z.GENERAL, "person", A.TRANSIT, "09:00", 13,
             L.NORMAL, None, history=(10, 0),
             known_gap="The dwell spread has a floor of only 1 s, so 2 s of tracking jitter "
             "counts as a historical deviation. Proposed: a floor relative to the mean."),
    Scenario("one long stay in a general zone", Z.GENERAL, "person", A.LOITERING, "09:00", 300,
             L.UNUSUAL, LOW, history=(60, 20),
             known_gap="The same long duration scores as both 'duration' and 'history', so one "
             "fact counts as two independent categories. Proposed: count it once."),
]  # fmt: skip


def run_classification_suite() -> SuiteResult:
    result = SuiteResult("Classification and alerts")
    confusion: Counter[str] = Counter()
    for s in SCENARIOS:
        label, priority, explanation = _process(s)
        wanted = f"{s.expected.value}/{s.alert.value if s.alert else 'no alert'}"
        got = f"{label.value}/{priority.value if priority else 'no alert'}"
        result.checks.append(
            Check(s.name, wanted == got, f"expected {wanted}, got {got}.", s.known_gap)
        )
        if s.expected != label:
            confusion[f"{s.expected.value} -> {label.value}"] += 1
        if not explanation.strip():
            result.checks.append(Check(f"{s.name}: explanation", False, "No explanation."))
    result.checks += _invariants()
    result.metrics = {
        "Labelled scenarios": len(SCENARIOS),
        "Correct label and alert": sum(c.passed for c in result.checks[: len(SCENARIOS)]),
        "Wrong labels (expected -> got)": dict(confusion) or "none",
    }
    return result


def _process(s: Scenario) -> tuple[ClassificationLabel, AlertPriority | None, str]:
    conn = init_db(get_connection("sqlite:///:memory:"))
    try:
        props, events = PropertyRepository(conn), EventRepository(conn)
        hour, minute = map(int, s.at.split(":"))
        start = (datetime(2026, 12, 18, hour, minute) - IST).replace(tzinfo=UTC)
        with db_transaction(conn):
            prop = props.create_property(
                Property(name="Eval", timezone=TZ, boundary=_box(77.0, 28.0, 0.004))
            )
            zone = props.add_zone(
                MonitoringZone(
                    property_id=prop.id,
                    name="Zone",
                    zone_type=s.zone,
                    polygon=_box(77.001, 28.001, 0.0008),
                    rules_config=s.rules,
                )
            )
            if s.history:
                events.upsert_baseline(
                    HistoricalBaseline(
                        property_id=prop.id,
                        zone_id=zone.id,
                        window_type="weekly",
                        hour_of_day=hour,
                        object_class=s.obj,
                        mean_count=3,
                        std_count=1,
                        mean_dwell_sec=s.history[0],
                        std_dwell_sec=s.history[1],
                        sample_size=20,
                    )
                )
            event = events.add_activity_event(
                ActivityEvent(
                    property_id=prop.id,
                    zone_id=zone.id,
                    track_id="t1",
                    object_class=s.obj,
                    activity_type=s.activity,
                    start_time=start,
                    end_time=start + timedelta(seconds=s.seconds),
                    duration_sec=s.seconds,
                    confidence=s.confidence,
                )
            )
        done = ActivityProcessor(conn).process_events([event])[0]
        alert = done.alert.alert
        return (
            done.classification.classification,
            alert.priority if alert else None,
            done.classification.explanation,
        )
    finally:
        conn.close()


def _invariants() -> list[Check]:
    """Check the scoring rules over every combination of evidence, not just the examples."""
    conn = init_db(get_connection("sqlite:///:memory:"))
    classifier = AnomalyClassifier(conn)
    policy = ClassificationPolicy()
    weights = {
        IndicatorCategory.LOCATION: policy.restricted_zone_weight,
        IndicatorCategory.TIME: policy.quiet_hours_weight,
        IndicatorCategory.DURATION: policy.max_dwell_weight,
        IndicatorCategory.HISTORY: policy.baseline_deviation_weight,
    }
    single: list[str] = []
    unsure: list[str] = []
    order: list[str] = []
    for flags in product([False, True], repeat=len(weights)):
        on = [c for c, used in zip(weights, flags, strict=True) if used]
        found = [Indicator(c, weights[c], c.value) for c in on]
        for conf in (policy.min_confidence, 0.6, policy.dangerous_min_confidence, 1.0):
            label = classifier._label_for(found, conf)[0]
            case = f"{[c.value for c in on]} at {conf}: {label.value}"
            if len(on) == 1 and label != L.UNUSUAL:
                single.append(case)
            if label == L.DANGEROUS and (conf < policy.dangerous_min_confidence or len(on) < 3):
                unsure.append(case)
            for extra in set(weights) - set(on):
                more = classifier._label_for(
                    [*found, Indicator(extra, weights[extra], extra.value)], conf
                )[0]
                if SEVERITY.index(more) < SEVERITY.index(label):
                    order.append(f"{case} + {extra.value}: {more.value}")
    conn.close()
    return [
        Check("one kind of evidence is never more than UNUSUAL", not single, "; ".join(single)),
        Check("DANGEROUS needs 3 kinds and high confidence", not unsure, "; ".join(unsure)),
        Check("more evidence never lowers the label", not order, "; ".join(order)),
    ]
