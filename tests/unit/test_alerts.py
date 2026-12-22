"""Phase 7: alert prioritization, duplicate suppression, lifecycle, escalation, notifications."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from surveillance.alerts import AlertAction, AlertError, AlertPolicy, AlertService
from surveillance.core.security import AuthError, Role, TokenPayload
from surveillance.db.repositories import (
    AlertRepository,
    DroneRepository,
    EventRepository,
    NotificationRepository,
    PropertyRepository,
    UserRepository,
)
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.drones import FlightLimits, PatrolMissionService, SimulatedDroneAdapter
from surveillance.notifications import InAppChannel, NotificationDispatcher, WebhookChannel
from surveillance.processing import ActivityProcessor
from surveillance.schemas import (
    ActivityEvent,
    ActivityType,
    AlertPriority,
    AlertSource,
    AlertStatus,
    ClassificationLabel,
    Drone,
    GeoPolygon,
    MonitoringZone,
    NotificationChannelType,
    NotificationPreference,
    NotificationTrigger,
    Property,
    ZoneType,
)

NIGHT = datetime(2026, 12, 15, 23, 0, tzinfo=UTC)
DAY = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)


def _box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    ring = [[lon0, lat0], [lon0 + size, lat0], [lon0 + size, lat0 + size], [lon0, lat0 + size]]
    return GeoPolygon(coordinates=[[*ring, ring[0]]])


class FakeOpener:
    """Stands in for urllib's urlopen; URLs containing 'fail' raise."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float) -> Any:
        if "fail" in request.full_url:
            raise OSError("connection refused")
        self.requests.append(request)
        return type("Resp", (), {"status": 200})()


class World:
    def __init__(self) -> None:
        self.conn = init_db(get_connection("sqlite:///:memory:"))
        props, users = PropertyRepository(self.conn), UserRepository(self.conn)
        with db_transaction(self.conn):
            self.prop = props.create_property(
                Property(name="Depot", boundary=_box(77.0, 28.0, 0.004))
            )
            other = props.create_property(
                Property(name="Elsewhere", boundary=_box(70.0, 20.0, 0.01))
            )
            self.vault = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Vault",
                    zone_type=ZoneType.RESTRICTED,
                    polygon=_box(77.001, 28.001, 0.0008),
                    rules_config={"quiet_hours": [22, 5]},
                )
            )
            self.parking = props.add_zone(
                MonitoringZone(
                    property_id=self.prop.id,
                    name="Parking",
                    zone_type=ZoneType.PARKING,
                    polygon=_box(77.002, 28.002, 0.0008),
                )
            )
            self.operator_acct = users.create_user(
                "operator", "pw-op-123", Role.OPERATOR, [self.prop.id]
            )
            self.reviewer_acct = users.create_user(
                "reviewer", "pw-rv-123", Role.REVIEWER, [self.prop.id]
            )
            users.create_user("viewer", "pw-vw-123", Role.VIEWER, [self.prop.id])
            users.create_user("stranger", "pw-st-123", Role.OPERATOR, [other.id])
            NotificationRepository(self.conn).replace_preferences(
                self.operator_acct.id,
                [
                    NotificationPreference(
                        user_id=self.operator_acct.id,
                        channel=NotificationChannelType.WEBHOOK,
                        target="https://hooks.example.test/ops",
                        min_priority=AlertPriority.MEDIUM,
                    ),
                    NotificationPreference(
                        user_id=self.operator_acct.id,
                        channel=NotificationChannelType.IN_APP,
                        min_priority=AlertPriority.HIGH,
                    ),
                ],
            )
        self.opener = FakeOpener()
        dispatcher = NotificationDispatcher(
            self.conn,
            {
                NotificationChannelType.IN_APP: InAppChannel(),
                NotificationChannelType.WEBHOOK: WebhookChannel("s3cret", opener=self.opener),
            },
            dashboard_base_url="http://dash.local",
        )
        self.alerts = AlertService(self.conn, dispatcher=dispatcher, policy=AlertPolicy())
        self.processor = ActivityProcessor(self.conn, alert_service=self.alerts)
        self.operator = self.actor(Role.OPERATOR, "operator")
        self.reviewer = self.actor(Role.REVIEWER, "reviewer")

    def actor(self, role: Role, name: str) -> TokenPayload:
        return TokenPayload(
            sub=str(uuid4()),
            username=name,
            role=role,
            property_ids=[str(self.prop.id)],
            exp=4_102_444_800,
        )

    def observe(
        self,
        zone: MonitoringZone,
        start: datetime,
        activity: ActivityType = ActivityType.TRANSIT,
        object_class: str = "person",
        confidence: float = 0.9,
        duration: float = 20.0,
        mission_id: UUID | None = None,
    ) -> Any:
        with db_transaction(self.conn):
            event = EventRepository(self.conn).add_activity_event(
                ActivityEvent(
                    property_id=self.prop.id,
                    zone_id=zone.id,
                    mission_id=mission_id,
                    track_id=f"trk-{uuid4().hex[:4]}",
                    object_class=object_class,
                    activity_type=activity,
                    start_time=start,
                    end_time=start + timedelta(seconds=duration),
                    duration_sec=duration,
                    confidence=confidence,
                    evidence_media_ids=[uuid4()],
                )
            )
        return self.processor.process_events([event])[0]

    def notifications(self, alert_id: UUID) -> list[Any]:
        return NotificationRepository(self.conn).list_for_alert(alert_id)


def test_priority_mapping_follows_policy() -> None:
    w = World()
    assert w.observe(w.parking, DAY).alert.action == AlertAction.NO_ALERT  # NORMAL
    assert w.observe(w.parking, DAY, confidence=0.3).alert.action == AlertAction.NO_ALERT  # UNKNOWN
    unknown_vault = w.observe(w.vault, DAY, confidence=0.3)
    assert unknown_vault.classification.classification == ClassificationLabel.UNKNOWN
    assert unknown_vault.alert.alert.priority == AlertPriority.LOW  # review item, not a threat


def test_alert_payload_and_notification_routing() -> None:
    w = World()
    result = w.observe(w.vault, NIGHT)  # restricted zone + quiet hours -> SUSPICIOUS
    outcome = result.alert
    assert outcome.action == AlertAction.CREATED
    alert = outcome.alert
    assert (
        alert.priority == AlertPriority.MEDIUM
        and alert.classification == ClassificationLabel.SUSPICIOUS
    )
    assert alert.zone_id == w.vault.id and alert.activity_event_id == result.event.id
    assert alert.evidence_refs == [str(m) for m in result.event.evidence_media_ids]
    assert "quiet hours" in alert.reason and alert.recommended_action

    by_user = {(n.user_id, n.channel) for n in outcome.notifications}
    # Operator: webhook (min MEDIUM) but not in-app (min HIGH). Reviewer and viewer: default
    # in-app. The user without access to this property gets nothing.
    assert (w.operator_acct.id, NotificationChannelType.WEBHOOK) in by_user
    assert (w.operator_acct.id, NotificationChannelType.IN_APP) not in by_user
    assert (w.reviewer_acct.id, NotificationChannelType.IN_APP) in by_user
    assert len(outcome.notifications) == 3

    sent = w.opener.requests[0]
    payload = json.loads(sent.data)
    assert payload["alert_id"] == str(alert.id) and payload["link"].startswith("http://dash.local")
    expected = hmac.new(b"s3cret", sent.data, hashlib.sha256).hexdigest()
    assert sent.headers["X-surveillance-signature"] == f"sha256={expected}"


def test_duplicates_are_suppressed_until_severity_or_evidence_changes() -> None:
    w = World()
    first = w.observe(w.vault, NIGHT).alert.alert
    sent_before = len(w.notifications(first.id))

    repeat = w.observe(w.vault, NIGHT + timedelta(minutes=5)).alert
    assert repeat.action == AlertAction.DUPLICATE_SUPPRESSED and repeat.alert.id == first.id
    assert repeat.alert.occurrence_count == 2 and len(repeat.alert.evidence_refs) == 2
    assert len(w.notifications(first.id)) == sent_before  # no new notifications

    w.alerts.acknowledge(w.reviewer, w.prop.id, first.id)
    upgrade = w.observe(
        w.vault, NIGHT + timedelta(minutes=10), ActivityType.LOITERING, duration=300
    )
    assert upgrade.classification.classification == ClassificationLabel.DANGEROUS
    assert upgrade.alert.action == AlertAction.UPGRADED
    upgraded = upgrade.alert.alert
    assert upgraded.priority == AlertPriority.HIGH and upgraded.status == AlertStatus.OPEN
    assert "Human verification" in upgraded.recommended_action
    assert {n.trigger for n in upgrade.alert.notifications} == {NotificationTrigger.UPGRADED}

    # Once the situation has been quiet longer than the window, it is a new alert.
    later = w.observe(w.vault, NIGHT + timedelta(hours=2)).alert
    assert later.action == AlertAction.CREATED and later.alert.id != first.id

    history = [e.action for e in AlertRepository(w.conn).list_events(w.prop.id, first.id)]
    assert history == ["created", "duplicate_suppressed", "acknowledged", "upgraded"]


def test_review_actions_enforce_roles_and_states() -> None:
    w = World()
    alert = w.observe(w.vault, NIGHT).alert.alert
    with pytest.raises(AuthError):
        w.alerts.acknowledge(w.actor(Role.VIEWER, "viewer"), w.prop.id, alert.id)
    with pytest.raises(AuthError):
        w.alerts.escalate(w.reviewer, w.prop.id, alert.id, "needs security")
    with pytest.raises(ValueError):
        w.alerts.resolve(w.reviewer, w.prop.id, alert.id, "  ")

    acked = w.alerts.acknowledge(w.reviewer, w.prop.id, alert.id, "looking")
    assert acked.acknowledged_by == "reviewer"
    closed = w.alerts.suppress(
        w.reviewer, w.prop.id, alert.id, "Night shift guard on patrol", ClassificationLabel.NORMAL
    )
    assert closed.status == AlertStatus.SUPPRESSED and closed.resolved_by == "reviewer"
    cls = EventRepository(w.conn).get_classification_for_event(alert.activity_event_id)  # type: ignore[arg-type]
    assert (
        cls is not None
        and cls.human_verified
        and cls.human_override_label == ClassificationLabel.NORMAL
    )
    with pytest.raises(AlertError, match="already closed"):
        w.alerts.resolve(w.reviewer, w.prop.id, alert.id, "again")


def test_unacknowledged_alerts_escalate_on_schedule() -> None:
    w = World()
    high = w.observe(w.vault, NIGHT, ActivityType.LOITERING, duration=300).alert.alert
    acked = w.observe(
        w.vault, NIGHT + timedelta(hours=3), ActivityType.LOITERING, duration=300
    ).alert.alert
    w.alerts.acknowledge(w.reviewer, w.prop.id, acked.id)
    low = w.observe(w.vault, DAY).alert.alert  # UNUSUAL -> LOW, never auto-escalates
    assert low.priority == AlertPriority.LOW

    created = high.created_at
    assert w.alerts.run_auto_escalation(created + timedelta(minutes=4)) == []
    first = w.alerts.run_auto_escalation(created + timedelta(minutes=6))
    assert [a.id for a in first] == [high.id] and first[0].escalation_level == 1
    # The operator's in-app preference is HIGH-only, but escalations reach them regardless.
    escalation_notes = [
        n for n in w.notifications(high.id) if n.trigger == NotificationTrigger.ESCALATED
    ]
    assert {n.user_id for n in escalation_notes} >= {w.operator_acct.id, w.reviewer_acct.id}

    assert w.alerts.run_auto_escalation(created + timedelta(minutes=8)) == []  # waits again
    second = w.alerts.run_auto_escalation(created + timedelta(minutes=12))
    assert second[0].escalation_level == 2
    for minutes in (18, 24, 30):
        w.alerts.run_auto_escalation(created + timedelta(minutes=minutes))
    final = AlertRepository(w.conn).get_alert(w.prop.id, high.id)
    assert final is not None and final.escalation_level == AlertPolicy().max_escalation_level


def test_failed_channel_is_recorded_and_bad_targets_rejected() -> None:
    w = World()
    with db_transaction(w.conn):
        NotificationRepository(w.conn).replace_preferences(
            w.reviewer_acct.id,
            [
                NotificationPreference(
                    user_id=w.reviewer_acct.id,
                    channel=NotificationChannelType.WEBHOOK,
                    target="https://fail.example.test/hook",
                )
            ],
        )
    outcome = w.observe(w.vault, NIGHT).alert
    statuses = {(n.user_id, n.status) for n in outcome.notifications}
    assert (w.reviewer_acct.id, "failed") in statuses
    assert (w.operator_acct.id, "sent") in statuses  # other recipients unaffected
    failed = next(n for n in outcome.notifications if n.status == "failed")
    assert "connection refused" in (failed.error or "")

    with pytest.raises(ValueError, match="https"):
        WebhookChannel().validate_target("http://insecure.example.test")
    with pytest.raises(ValueError):
        w.alerts.dispatcher.validate_preference(
            NotificationPreference(
                user_id=w.reviewer_acct.id, channel=NotificationChannelType.EMAIL, target="x@y.z"
            )
        )  # email channel not configured in this test


def test_drone_safety_actions_raise_alerts_with_telemetry() -> None:
    w = World()
    with db_transaction(w.conn):
        drone = DroneRepository(w.conn).register_drone(
            Drone(property_id=w.prop.id, callsign="P-1", home_lat=28.0002, home_lon=77.0002)
        )
    missions = PatrolMissionService(
        w.conn, limits=FlightLimits(), on_safety_event=w.alerts.raise_drone_safety_alert
    )
    adapter = SimulatedDroneAdapter(
        drone, start_time=NIGHT, scheduled_faults={15.0: {"gps_fix": False}}
    )
    missions.sync_telemetry(w.prop.id, adapter)
    planned = missions.plan_mission(w.operator, w.prop.id, drone.id)
    missions.approve_mission(w.operator, w.prop.id, planned.mission.id)
    missions.run_mission(w.prop.id, planned.mission.id, adapter)

    alerts = AlertRepository(w.conn).list_alerts(w.prop.id)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.source == AlertSource.DRONE_SAFETY and alert.priority == AlertPriority.HIGH
    assert alert.mission_id == planned.mission.id and alert.drone_id == drone.id
    assert "GPS" in alert.reason
    assert alert.telemetry_snapshot["gps_fix"] is False
    assert alert.telemetry_snapshot["source"] == "flight_controller"

    # Activity seen during that mission carries the drone telemetry closest to the event.
    seen = w.observe(w.vault, NIGHT + timedelta(seconds=10), mission_id=planned.mission.id)
    snapshot = seen.alert.alert.telemetry_snapshot
    assert snapshot["mission_id"] == str(planned.mission.id)
    assert datetime.fromisoformat(snapshot["time"]) <= NIGHT + timedelta(seconds=10)
