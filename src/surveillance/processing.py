"""Event processing chain: activity events (Phase 3) -> classification (Phase 4) ->
alerts and notifications (Phase 7). This is the single entry point new events go through."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from surveillance.alerts.service import AlertOutcome, AlertService
from surveillance.analytics.anomaly import AnomalyClassifier
from surveillance.db.session import db_transaction
from surveillance.schemas.vision import ActivityClassification, ActivityEvent
from surveillance.storage.vector_store import BaseVectorStore


@dataclass
class ProcessedEvent:
    event: ActivityEvent
    classification: ActivityClassification
    alert: AlertOutcome


class ActivityProcessor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        classifier: AnomalyClassifier | None = None,
        alert_service: AlertService | None = None,
        vector_store: BaseVectorStore | None = None,
    ) -> None:
        self.conn = conn
        self.classifier = classifier or AnomalyClassifier(conn, vector_store=vector_store)
        self.alerts = alert_service or AlertService(conn)

    def process_events(self, events: Iterable[ActivityEvent]) -> list[ProcessedEvent]:
        """Classify each event (oldest first) and create, update, or suppress alerts."""
        results: list[ProcessedEvent] = []
        for event in sorted(events, key=lambda e: e.start_time):
            with db_transaction(self.conn):
                classification = self.classifier.classify_event(event)
            results.append(
                ProcessedEvent(
                    event, classification, self.alerts.process_classification(event, classification)
                )
            )
        return results
