"""Phase 8: time ranges, exact analytics, reports, comparisons, flight summaries, agent tools.

Data comes from ``evaluation.demo_site.Site`` (hand-counted; clock fixed at 2026-12-18 12:00 IST).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from surveillance.agents import SurveillanceToolkit
from surveillance.core.security import Role
from surveillance.core.timeranges import Period, TimeRangeResolver
from surveillance.db.repositories import DroneRepository, PropertyRepository
from surveillance.db.session import db_transaction
from surveillance.evaluation.demo_site import IST, NOW, TZ, Site, _box, local
from surveillance.reporting import (
    ActivityAnalytics,
    Dimension,
    ReportService,
    render_comparison_markdown,
    render_report_markdown,
    summarize_flight,
)
from surveillance.schemas import PatrolMission, Property

# ---------------------------------------------------------------------- time ranges


def test_named_periods_use_local_calendar() -> None:
    r = TimeRangeResolver(TZ)
    today = r.resolve(Period.TODAY, NOW)
    assert today.start == local(18, 0) and today.end == local(19, 0)
    assert today.to_dict(NOW)["in_progress"] is True
    yesterday = r.resolve("yesterday", NOW)
    assert (yesterday.start, yesterday.end) == (local(17, 0), local(18, 0))
    week = r.resolve(Period.THIS_WEEK, NOW)  # Monday 14th to Monday 21st
    assert (week.start, week.end) == (local(14, 0), local(21, 0))
    assert r.resolve(Period.LAST_WEEK, NOW).start == local(7, 0)
    month = r.resolve(Period.LAST_MONTH, NOW)
    assert month.start == (datetime(2026, 11, 1) - IST).replace(tzinfo=UTC)
    assert month.end == local(1, 0)
    assert r.resolve(Period.LAST_24H, NOW).start == NOW - timedelta(hours=24)


def test_custom_dates_are_inclusive_and_naive_times_are_local() -> None:
    r = TimeRangeResolver(TZ)
    rng = r.resolve(Period.CUSTOM, NOW, start="2026-12-16", end="2026-12-17")
    assert (rng.start, rng.end) == (local(16, 0), local(18, 0))  # both days included
    night = r.resolve(Period.CUSTOM, NOW, start="2026-12-17T22:00", end="2026-12-18T02:00")
    assert (night.start, night.end) == (local(17, 22), local(18, 2))
    offset = r.resolve(Period.CUSTOM, NOW, start="2026-12-17T00:00+00:00", end="2026-12-18")
    assert offset.start == datetime(2026, 12, 17, tzinfo=UTC)
    with pytest.raises(ValueError, match="needs a local date"):
        r.resolve(Period.DATE, NOW)
    with pytest.raises(ValueError, match="use the period argument"):
        r.resolve(Period.CUSTOM, NOW, start="yesterday", end="today")
    with pytest.raises(ValueError, match="after its start"):
        r.resolve(Period.CUSTOM, NOW, start="2026-12-18", end="2026-12-16")


def test_daylight_saving_days_have_their_real_length() -> None:
    r = TimeRangeResolver("America/New_York")
    spring = r.resolve(Period.DATE, NOW, on="2026-03-08")
    autumn = r.resolve(Period.DATE, NOW, on=date(2026, 11, 1))
    assert spring.to_dict(NOW)["hours"] == 23
    assert autumn.to_dict(NOW)["hours"] == 25


def test_previous_period_is_same_kind() -> None:
    r = TimeRangeResolver(TZ)
    assert r.previous(r.resolve(Period.TODAY, NOW)).start == local(17, 0)
    assert r.previous(r.resolve(Period.THIS_WEEK, NOW)).start == local(7, 0)
    november = r.previous(r.resolve(Period.THIS_MONTH, NOW))
    assert november.to_dict(NOW)["hours"] == 30 * 24
    rolling = r.resolve(Period.LAST_24H, NOW)
    assert r.previous(rolling).end == rolling.start


@pytest.fixture(scope="module")
def site() -> Site:
    return Site()


def today(site: Site):  # type: ignore[no-untyped-def]
    return TimeRangeResolver(TZ).resolve(Period.TODAY, NOW)


# ---------------------------------------------------------------------- analytics


def test_summary_counts_are_exact_and_use_effective_labels(site: Site) -> None:
    a = ActivityAnalytics(site.conn)
    s = a.summarize(site.prop.id, today(site), [Dimension.ZONE, Dimension.LABEL])
    assert s["total_events"] == 5 and s["complete"] is True
    assert s["by_label"] == {"NORMAL": 2, "DANGEROUS": 1, "UNCLASSIFIED": 1, "UNUSUAL": 1}
    groups = {(g["key"]["zone"], g["key"]["label"]): g["events"] for g in s["groups"]}
    assert groups[("Vault", "NORMAL")] == 1  # human override wins over SUSPICIOUS
    assert groups[("Gate", "UNCLASSIFIED")] == 1
    hours = a.summarize(site.prop.id, today(site), [Dimension.LOCAL_HOUR])
    assert {g["key"]["local_hour"] for g in hours["groups"]} == {0, 9, 10, 11}

    # Event at exactly local midnight belongs to today only; 23:59:59 stays yesterday.
    yesterday = TimeRangeResolver(TZ).resolve(Period.YESTERDAY, NOW)
    assert a.summarize(site.prop.id, yesterday)["total_events"] == 3


def test_tools_truncate_lists_but_summaries_stay_exact(site: Site) -> None:
    tools = site.tools()
    pid = str(site.prop.id)
    listed = tools["query_activity_events"](property_id=pid, on="2026-12-16")
    assert listed["truncated"] is True and len(listed["events"]) == 50
    assert "summarize_activity" in listed["message"]
    exact = tools["summarize_activity"](property_id=pid, on="2026-12-16", group_by=["object_class"])
    assert exact["total_events"] == 60 and exact["groups"][0]["key"] == {"object_class": "truck"}

    normal_today = tools["query_activity_events"](property_id=pid, period="today", label="normal")
    assert {e["event"]["id"] for e in normal_today["events"]} == {str(site.e2.id), str(site.e3.id)}
    assert normal_today["events"][0]["zone_name"] in {"Vault", "Gate"}
    loiter = tools["query_activity_events"](
        property_id=pid, period="today", activity_type="loitering"
    )
    assert [e["event"]["id"] for e in loiter["events"]] == [str(site.e1.id)]
    # Naive times are property-local.
    morning = tools["query_activity_events"](
        property_id=pid, start_iso="2026-12-18T08:30", end_iso="2026-12-18T10:30"
    )
    assert len(morning["events"]) == 2

    rng = tools["resolve_time_range"](property_id=pid, period="yesterday")
    assert rng["now_local"] == "2026-12-18T12:00:00+05:30"
    assert rng["range"]["start_local"] == "2026-12-17T00:00:00+05:30"
    assert rng["previous_range"]["start_local"] == "2026-12-16T00:00:00+05:30"

    missing = tools["summarize_activity"](property_id=pid)
    assert "time range is required" in missing["error"]
    bad = tools["resolve_time_range"](property_id=pid, period="fortnight")
    assert "Invalid period 'fortnight'" in bad["error"]


def test_new_tools_enforce_property_isolation(site: Site) -> None:
    tools = site.tools()
    other = str(site.other.id)
    for name, args in [
        ("resolve_time_range", {"period": "today"}),
        ("summarize_activity", {"period": "today"}),
        ("generate_property_report", {"period": "today"}),
        ("compare_periods", {"period": "today"}),
        ("get_mission_flight_summary", {"mission_id": str(site.mission.id)}),
        ("get_alert_details", {"alert_id": str(site.a1.id)}),
    ]:
        assert "lacks access" in tools[name](property_id=other, **args)["error"], name
    # A real mission ID under the wrong (but authorized) property is not found.
    with db_transaction(site.conn):
        second = PropertyRepository(site.conn).create_property(
            Property(name="Second", boundary=_box(71, 21, 0.01))
        )
    admin = SurveillanceToolkit(site.conn, site.actor(Role.ADMIN), clock=lambda: NOW).build_tools()
    out = json.loads(
        admin["get_mission_flight_summary"].invoke(
            {"property_id": str(second.id), "mission_id": str(site.mission.id)}
        )
    )
    assert "not found" in out["error"]


# ---------------------------------------------------------------------- report


def test_daily_report_matches_hand_counts(site: Site) -> None:
    report = ReportService(site.conn).build_report(site.prop.id, today(site), NOW)
    act = report["activity"]
    assert act["total_events"] == 5
    assert act["by_label"] == {
        "NORMAL": 2,
        "UNUSUAL": 1,
        "SUSPICIOUS": 0,
        "UNKNOWN": 0,
        "DANGEROUS": 1,
        "UNCLASSIFIED": 1,
    }
    assert act["human_verified"] == 1
    zones = {z["zone"]: (z["events"], z["not_normal"]) for z in act["by_zone"]}
    assert zones == {"Gate": (3, 1), "Vault": (2, 1)}
    assert [e["event_id"] for e in act["notable_events"]] == [str(site.e1.id), str(site.e4.id)]
    assert act["notable_events"][0]["time_local"] == "2026-12-18T09:00:00+05:30"
    assert act["max_dwell_sec"] == 300

    alerts = report["alerts"]
    assert alerts["created_in_period"] == 2
    assert alerts["by_priority"] == {"HIGH": 1, "MEDIUM": 1, "LOW": 0}
    assert alerts["by_current_status"] == {"open": 1, "resolved": 1}
    assert [a["alert_id"] for a in alerts["listed"]] == [str(site.a1.id), str(site.a2.id)]
    assert alerts["active_now_by_priority"] == {"HIGH": 1, "MEDIUM": 0, "LOW": 1}

    patrols = report["patrols"]
    assert patrols["missions_created"] == 1 and patrols["flown"] == 1
    assert patrols["total_flight_sec"] == 199.0
    assert patrols["interrupted"][0]["reason"] == "GPS fix lost"
    assert report["drones"][0]["callsign"] == "P-1"

    assert set(report["evidence"]["event_ids"]) == {str(site.e1.id), str(site.e4.id)}
    assert any("in progress" in n for n in report["data_notes"])
    assert any("no classification" in n for n in report["data_notes"])

    md = render_report_markdown(report)
    assert "# Depot — activity report" in md and "| Vault | 2 | 1 |" in md
    assert f"event `{site.e1.id}`" in md and "GPS fix lost" in md


def test_comparison_today_vs_yesterday(site: Site) -> None:
    r = TimeRangeResolver(TZ)
    cur = r.resolve(Period.TODAY, NOW)
    cmp = ReportService(site.conn).compare(site.prop.id, cur, r.previous(cur), NOW)
    assert cmp["events"] == {"current": 5, "previous": 3, "change": 2, "change_pct": 66.7}
    labels = {row["key"]: row for row in cmp["by_label"]}
    assert labels["DANGEROUS"]["change_pct"] is None  # 1 vs 0: undefined, not infinite
    assert labels["SUSPICIOUS"] == {
        "key": "SUSPICIOUS",
        "current": 0,
        "previous": 1,
        "change": -1,
        "change_pct": -100.0,
    }
    alerts = {row["key"]: (row["current"], row["previous"]) for row in cmp["alerts_by_priority"]}
    assert alerts == {"HIGH": (1, 0), "MEDIUM": (1, 0), "LOW": (0, 1)}
    assert any("in progress" in n for n in cmp["data_notes"])
    assert "Events: 5 vs 3 (+2, +66.7%)" in render_comparison_markdown(cmp)


def test_flight_summary_from_telemetry(site: Site) -> None:
    samples = DroneRepository(site.conn).list_mission_telemetry(site.mission.id, limit=None)
    f = summarize_flight(site.mission, samples, max_track_points=50)
    assert f["samples"] == 200 and f["flight_duration_sec"] == 199.0
    assert f["battery"]["start_pct"] == 100.0 and f["battery"]["min_pct"] == 92.55
    assert f["battery"]["end_pct"] == pytest.approx(92.599, abs=0.01)
    assert f["health"] == {
        "gps_lost_samples": 20,
        "link_lost_samples": 0,
        "camera_fault_samples": 0,
        "warnings": ["GPS_LOST"],
    }
    assert len(f["track"]) == 50 and f["track"][0]["time"] == samples[0].time.isoformat()
    assert f["track"][-1]["time"] == samples[-1].time.isoformat()
    assert f["distance_m"] > 200 and f["waypoints_completed"] == 2

    empty = summarize_flight(PatrolMission(property_id=site.prop.id, drone_id=site.drone.id), [])
    assert empty["samples"] == 0 and "No telemetry" in empty["message"]


def test_alert_details_tool_returns_history(site: Site) -> None:
    out = site.tools()["get_alert_details"](property_id=str(site.prop.id), alert_id=str(site.a1.id))
    assert [h["action"] for h in out["history"]] == ["created", "escalated"]
    assert out["notifications"] == {"sent": 0, "failed": 0}
    alerts = site.tools()["list_alerts"](property_id=str(site.prop.id), period="yesterday")
    assert [a["priority"] for a in alerts["alerts"]] == ["LOW"]
    active = site.tools()["list_alerts"](property_id=str(site.prop.id), active_only=True)
    assert sorted(a["priority"] for a in active["alerts"]) == ["HIGH", "LOW"]
