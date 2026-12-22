"""Configurable alert policy: which classifications raise alerts, at what priority, and when
duplicates are suppressed or escalated. Nothing here is property-specific."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from surveillance.schemas.alerts import AlertPriority
from surveillance.schemas.property import ZoneType
from surveillance.schemas.vision import ClassificationLabel

H, M, L = AlertPriority.HIGH, AlertPriority.MEDIUM, AlertPriority.LOW


def _frozen(d: dict) -> Mapping:  # type: ignore[type-arg]
    return MappingProxyType(d)


@dataclass(frozen=True)
class AlertPolicy:
    # Classification -> priority. None means "record only, no alert".
    priority_by_label: Mapping[ClassificationLabel, AlertPriority | None] = field(
        default_factory=lambda: _frozen(
            {
                ClassificationLabel.DANGEROUS: H,
                ClassificationLabel.SUSPICIOUS: M,
                ClassificationLabel.UNUSUAL: L,
                ClassificationLabel.UNKNOWN: None,
                ClassificationLabel.NORMAL: None,
            }
        )
    )
    # UNKNOWN never means suspicious, but uncertain activity in these zones is worth a look.
    unknown_review_zone_types: frozenset[ZoneType] = frozenset({ZoneType.RESTRICTED})
    unknown_review_priority: AlertPriority = L

    # Observations of the same object class in the same zone are one ongoing situation while
    # the gap between observations stays below this window. This groups by situation, not by
    # identity: it never claims two tracks are the same physical object.
    dedup_window_minutes: float = 30.0
    # A repeat observation re-notifies when severity rises or confidence rises by this much.
    material_confidence_delta: float = 0.15
    max_evidence_refs: int = 50

    # Unacknowledged alerts escalate after these delays; LOW never auto-escalates.
    escalate_after_minutes: Mapping[AlertPriority, float] = field(
        default_factory=lambda: _frozen({H: 5.0, M: 30.0})
    )
    max_escalation_level: int = 3

    # Deterministic drone safety actions -> priority.
    drone_action_priority: Mapping[str, AlertPriority] = field(
        default_factory=lambda: _frozen(
            {"land_immediately": H, "recovery_needed": H, "return_to_home": M}
        )
    )

    recommended_actions: Mapping[AlertPriority, str] = field(
        default_factory=lambda: _frozen(
            {
                H: "Review the evidence now. If the threat is confirmed, follow the site "
                "emergency procedure and escalate; otherwise suppress it as a false positive.",
                M: "Review the keyframes and telemetry during this shift, then acknowledge, "
                "resolve, or escalate.",
                L: "Informational: review when convenient. No immediate action required.",
            }
        )
    )
    dangerous_note: str = (
        "Human verification is required before any external escalation (e.g. police)."
    )
    drone_recommended_action: str = (
        "Check the drone's status and location, recover it if it landed away from the dock, "
        "and review the interrupted mission before resuming."
    )

    def priority_for(self, label: ClassificationLabel, zone_type: ZoneType) -> AlertPriority | None:
        if label == ClassificationLabel.UNKNOWN and zone_type in self.unknown_review_zone_types:
            return self.unknown_review_priority
        return self.priority_by_label.get(label)
