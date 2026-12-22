"""Phase 7 API: auth, property isolation, alert triage, missions, media, notifications."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from surveillance.api.app import create_app
from surveillance.config import Settings
from surveillance.core.security import Role
from surveillance.db.repositories import (
    DroneRepository,
    EventRepository,
    PropertyRepository,
    UserRepository,
)
from surveillance.db.session import db_transaction, get_connection
from surveillance.processing import ActivityProcessor
from surveillance.schemas import (
    ActivityEvent,
    ActivityType,
    Drone,
    DroneStatus,
    GeoPolygon,
    MediaAsset,
    MediaType,
    MonitoringZone,
    Property,
    ZoneType,
)
from surveillance.storage.media_store import LocalMediaStore
from surveillance.workers import build_alert_service

JPEG = cv2.imencode(".jpg", np.zeros((8, 8, 3), dtype=np.uint8))[1].tobytes()
NIGHT = datetime.now(UTC).replace(hour=23, minute=0, second=0, microsecond=0) - timedelta(days=1)


def _box(lon0: float, lat0: float, size: float) -> GeoPolygon:
    ring = [[lon0, lat0], [lon0 + size, lat0], [lon0 + size, lat0 + size], [lon0, lat0 + size]]
    return GeoPolygon(coordinates=[[*ring, ring[0]]])


@pytest.fixture()
def site(tmp_path: Path) -> dict[str, Any]:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        media_storage_root=tmp_path / "media",
        simulator_speedup=None,
    )
    app = create_app(settings, start_background_workers=False, run_missions_inline=True)
    conn = get_connection(settings.database_url)
    props, users = PropertyRepository(conn), UserRepository(conn)
    with db_transaction(conn):
        prop = props.create_property(Property(name="Depot", boundary=_box(77.0, 28.0, 0.004)))
        other = props.create_property(Property(name="Other", boundary=_box(70.0, 20.0, 0.004)))
        vault = props.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Vault",
                zone_type=ZoneType.RESTRICTED,
                polygon=_box(77.001, 28.001, 0.0008),
                rules_config={"quiet_hours": [22, 5]},
            )
        )
        for name, role, scope in [
            ("oper", Role.OPERATOR, [prop.id]),
            ("rev", Role.REVIEWER, [prop.id]),
            ("view", Role.VIEWER, [prop.id]),
            ("outsider", Role.OPERATOR, [other.id]),
        ]:
            users.create_user(name, f"{name}-password", role, scope)
        drone = DroneRepository(conn).register_drone(
            Drone(property_id=prop.id, callsign="P-1", home_lat=28.0002, home_lon=77.0002)
        )
        uri = LocalMediaStore(settings.media_storage_root).save_bytes(
            prop.id, None, "kf.jpg", JPEG, NIGHT
        )
        media = EventRepository(conn).add_media_asset(
            MediaAsset(
                property_id=prop.id,
                media_type=MediaType.KEYFRAME,
                storage_uri=uri,
                start_time=NIGHT,
            )
        )
        event = EventRepository(conn).add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=vault.id,
                track_id="t1",
                object_class="person",
                activity_type=ActivityType.TRANSIT,
                start_time=NIGHT,
                end_time=NIGHT + timedelta(seconds=20),
                duration_sec=20,
                confidence=0.9,
                evidence_media_ids=[media.id],
            )
        )
    ActivityProcessor(conn, alert_service=build_alert_service(conn, settings)).process_events(
        [event]
    )
    conn.close()
    return {"client": TestClient(app), "prop": prop, "other": other, "drone": drone, "media": media}


def _login(client: TestClient, user: str) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/token", json={"username": user, "password": f"{user}-password"}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_auth_and_property_isolation(site: dict[str, Any]) -> None:
    c, pid = site["client"], site["prop"].id
    assert c.get("/health").json()["simulated_drones_only"] is True
    assert (
        c.post("/api/v1/auth/token", json={"username": "op", "password": "nope"}).status_code == 401
    )
    assert c.get(f"/api/v1/properties/{pid}/alerts").status_code == 401
    assert (
        c.get(
            f"/api/v1/properties/{pid}/alerts", headers={"Authorization": "Bearer junk"}
        ).status_code
        == 401
    )

    outsider = _login(c, "outsider")
    assert c.get(f"/api/v1/properties/{pid}/alerts", headers=outsider).status_code == 403
    assert [p["id"] for p in c.get("/api/v1/properties", headers=outsider).json()] == [
        str(site["other"].id)
    ]
    media_url = f"/api/v1/properties/{pid}/media/{site['media'].id}"
    assert c.get(media_url, headers=outsider).status_code == 403
    # Asking for this property's media under another property id finds nothing.
    other_url = f"/api/v1/properties/{site['other'].id}/media/{site['media'].id}"
    assert c.get(other_url, headers=outsider).status_code == 404

    viewer = _login(c, "view")
    image = c.get(media_url, headers=viewer)
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert image.headers["cache-control"] == "private, no-store"


def test_alert_triage_flow(site: dict[str, Any]) -> None:
    c, pid = site["client"], site["prop"].id
    viewer, rev, op = _login(c, "view"), _login(c, "rev"), _login(c, "oper")

    alerts = c.get(f"/api/v1/properties/{pid}/alerts?active_only=true", headers=viewer).json()
    assert len(alerts) == 1 and alerts[0]["priority"] == "MEDIUM"
    aid = alerts[0]["id"]
    detail = c.get(f"/api/v1/properties/{pid}/alerts/{aid}", headers=viewer).json()
    assert detail["history"][0]["action"] == "created"
    assert detail["evidence"][0]["available"] and detail["evidence"][0]["url"].endswith(
        str(site["media"].id)
    )

    assert (
        c.post(
            f"/api/v1/properties/{pid}/alerts/{aid}/acknowledge", json={}, headers=viewer
        ).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/properties/{pid}/alerts/{aid}/escalate",
            json={"reason": "call security"},
            headers=rev,
        ).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/properties/{pid}/alerts/{aid}/acknowledge",
            json={"note": "on it"},
            headers=rev,
        ).json()["status"]
        == "acknowledged"
    )
    esc = c.post(
        f"/api/v1/properties/{pid}/alerts/{aid}/escalate",
        json={"reason": "call security"},
        headers=op,
    )
    assert esc.json()["status"] == "escalated" and esc.json()["escalation_level"] == 1
    done = c.post(
        f"/api/v1/properties/{pid}/alerts/{aid}/resolve",
        json={"note": "guard checked, all clear"},
        headers=op,
    )
    assert done.json()["status"] == "resolved"
    again = c.post(
        f"/api/v1/properties/{pid}/alerts/{aid}/resolve", json={"note": "again"}, headers=op
    )
    assert again.status_code == 409

    inbox = c.get("/api/v1/notifications", headers=rev).json()
    assert {n["trigger"] for n in inbox} == {"created", "escalated"}
    assert c.post(f"/api/v1/notifications/{inbox[0]['id']}/read", headers=rev).status_code == 204
    assert (
        len(c.get("/api/v1/notifications?unread_only=true", headers=rev).json()) == len(inbox) - 1
    )

    overview = c.get(f"/api/v1/properties/{pid}/overview", headers=viewer).json()
    assert overview["active_alerts"] == {} or sum(overview["active_alerts"].values()) == 0


def test_notification_preferences(site: dict[str, Any]) -> None:
    c = site["client"]
    rev = _login(c, "rev")
    bad = c.put(
        "/api/v1/notification-preferences",
        json=[{"channel": "webhook", "target": "http://x.test"}],
        headers=rev,
    )
    assert bad.status_code == 422
    no_email = c.put(
        "/api/v1/notification-preferences",
        json=[{"channel": "email", "target": "a@b.test"}],
        headers=rev,
    )
    assert no_email.status_code == 422  # SMTP is not configured in tests
    foreign = c.put(
        "/api/v1/notification-preferences",
        json=[{"channel": "in_app", "property_id": str(site["other"].id)}],
        headers=rev,
    )
    assert foreign.status_code == 403
    ok = c.put(
        "/api/v1/notification-preferences",
        json=[
            {"channel": "webhook", "target": "https://hooks.example.test/x", "min_priority": "HIGH"}
        ],
        headers=rev,
    )
    assert ok.status_code == 200
    assert (
        c.get("/api/v1/notification-preferences", headers=rev).json()[0]["min_priority"] == "HIGH"
    )


def test_mission_lifecycle_requires_human_approval(site: dict[str, Any]) -> None:
    c, pid, drone = site["client"], site["prop"].id, site["drone"]
    viewer, op = _login(c, "view"), _login(c, "oper")

    status_list = c.get(f"/api/v1/properties/{pid}/drones", headers=viewer).json()
    assert status_list[0]["drone"]["callsign"] == "P-1" and status_list[0]["latest_telemetry"]

    body = {"drone_id": str(drone.id), "trigger_type": "scheduled"}
    assert (
        c.post(f"/api/v1/properties/{pid}/missions", json=body, headers=viewer).status_code == 403
    )
    planned = c.post(f"/api/v1/properties/{pid}/missions", json=body, headers=op)
    assert planned.status_code == 201, planned.text
    mid = planned.json()["mission"]["id"]
    assert planned.json()["can_be_approved"] is True

    assert c.post(f"/api/v1/properties/{pid}/missions/{mid}/start", headers=op).status_code == 409
    assert (
        c.post(f"/api/v1/properties/{pid}/missions/{mid}/approve", headers=op).json()["status"]
        == "approved"
    )
    started = c.post(f"/api/v1/properties/{pid}/missions/{mid}/start", headers=op)
    assert started.status_code == 202 and started.json()["simulated"] is True

    mission = c.get(f"/api/v1/properties/{pid}/missions/{mid}", headers=viewer).json()
    assert mission["status"] == "completed" and len(mission["track"]) > 10
    tel = c.get(
        f"/api/v1/properties/{pid}/drones/{drone.id}/telemetry?mission_id={mid}", headers=viewer
    )
    assert len(tel.json()) == len(mission["track"])


# ---------------------------------------------------------------------- dashboard


def test_dashboard_client_against_api(site: dict[str, Any]) -> None:
    from surveillance.dashboard.client import ApiError, DashboardClient

    dash = DashboardClient(http=site["client"])
    user = dash.login("rev", "rev-password")
    assert user["role"] == "reviewer"
    pid = str(site["prop"].id)
    alert = dash.alerts(pid, active_only=True)[0]
    detail = dash.alert(pid, alert["id"])
    assert dash.media(detail["evidence"][0]["url"]).startswith(b"\xff\xd8")
    assert (
        dash.alert_action(pid, alert["id"], "acknowledge", note="seen")["status"] == "acknowledged"
    )
    with pytest.raises(ApiError) as exc:
        dash.plan_mission(pid, str(site["drone"].id), "scheduled", None)
    assert exc.value.status_code == 403


def test_dashboard_pages_render(site: dict[str, Any]) -> None:
    from importlib.util import find_spec

    from streamlit.testing.v1 import AppTest

    from surveillance.dashboard.client import DashboardClient

    dashboard_app = find_spec("surveillance.dashboard.app")
    assert dashboard_app is not None and dashboard_app.origin

    dash = DashboardClient(http=site["client"])
    user = dash.login("oper", "oper-password")
    at = AppTest.from_file(dashboard_app.origin, default_timeout=30)
    at.session_state["client"] = dash
    at.session_state["user"] = user
    at.run()
    assert not at.exception, at.exception
    pages = [
        "Overview",
        "Alerts",
        "Drones",
        "Missions",
        "Events & evidence",
        "Reports",
        "Assistant",
    ]
    for page in [*pages, "Notifications"]:
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, f"{page}: {at.exception}"
        assert not at.error, f"{page}: {[e.value for e in at.error]}"
        assert at.title[0].value.endswith(page)


def test_grounded_drone_is_not_resynced_or_approved(site: dict[str, Any]) -> None:
    c, pid, drone = site["client"], site["prop"].id, site["drone"]
    op = _login(c, "oper")
    c.get(f"/api/v1/properties/{pid}/drones", headers=op)  # first sync while docked
    conn = get_connection(c.app.state.runtime.settings.database_url)
    with db_transaction(conn):
        DroneRepository(conn).update_drone_status(drone.id, DroneStatus.ERROR)
        before = DroneRepository(conn).get_latest_telemetry(drone.id)
    planned = c.post(
        f"/api/v1/properties/{pid}/missions", json={"drone_id": str(drone.id)}, headers=op
    ).json()
    assert planned["can_be_approved"] is False
    assert any("error" in v for v in planned["safety"]["violations"])
    mid = planned["mission"]["id"]
    assert c.post(f"/api/v1/properties/{pid}/missions/{mid}/approve", headers=op).status_code == 409
    assert DroneRepository(conn).get_latest_telemetry(drone.id) == before  # nothing invented
    conn.close()
