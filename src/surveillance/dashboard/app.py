"""Streamlit operations dashboard (prototype).

Run:  streamlit run src/surveillance/dashboard/app.py
API location comes from DASHBOARD_API_URL (default http://localhost:8000).
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable
from typing import Any

import pandas as pd
import streamlit as st

from surveillance.dashboard.client import ApiError, DashboardClient

API_URL = os.environ.get("DASHBOARD_API_URL", "http://localhost:8000")
REFRESH_SEC = int(os.environ.get("DASHBOARD_REFRESH_SEC", "10"))
PRIORITY_BADGE = {"HIGH": "🔴 HIGH", "MEDIUM": "🟠 MEDIUM", "LOW": "🟡 LOW"}
LABELS = ["NORMAL", "UNUSUAL", "SUSPICIOUS", "DANGEROUS", "UNKNOWN"]


def client() -> DashboardClient:
    if "client" not in st.session_state:
        st.session_state.client = DashboardClient(API_URL)
    return st.session_state.client


def report_api_error(exc: ApiError) -> None:
    """Show an API failure as a message. An expired session goes back to the sign-in page."""
    if exc.status_code == 401:  # token expired or account disabled
        st.session_state.clear()
        st.session_state.notice = "Your session has expired. Please sign in again."
        st.rerun(scope="app")
    st.error(exc.detail)


def guarded(fn: Callable[..., None]) -> Callable[..., None]:
    """Keep a page or auto-refreshing fragment alive when an API call fails.

    Fragments rerun on their own timer, outside main()'s error handling, so each one
    needs its own guard. Put this *below* @st.fragment.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        try:
            fn(*args, **kwargs)
        except ApiError as exc:
            report_api_error(exc)

    return wrapper


def run_action(fn: Any, success: str) -> None:
    """Run an API call from a button; show the API's reason when it refuses."""
    try:
        fn()
        st.toast(success)
        st.rerun()
    except ApiError as exc:
        report_api_error(exc)


def show_evidence(url: str, caption: str | None = None, width: int | None = None) -> None:
    """Render one evidence image; a missing or unreadable file never breaks the page."""
    try:
        st.image(client().media(url), caption=caption, width=width or "content")
    except ApiError as exc:
        st.caption(f"Evidence unavailable: {exc.detail}")
    except Exception:  # corrupt or non-image file
        st.caption("Evidence file could not be displayed.")


def ok(flag: bool) -> str:
    return "ok" if flag else "LOST"


def yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


def can(*roles: str) -> bool:
    return st.session_state.user["role"] in roles


# ---------------------------------------------------------------------- login


def login_page() -> None:
    st.title("Property Surveillance — Sign in")
    if notice := st.session_state.pop("notice", None):
        st.info(notice)
    with st.form("login"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            try:
                st.session_state.user = client().login(username, password)
                st.rerun()
            except ApiError as exc:
                st.error(exc.detail)
            except Exception as exc:  # anything unexpected; network errors arrive as ApiError
                st.error(f"Sign-in failed against the API at {API_URL}: {exc}")


# ---------------------------------------------------------------------- pages


@st.fragment(run_every=REFRESH_SEC)
@guarded
def overview_page(pid: str) -> None:
    data = client().overview(pid)
    counts = data["active_alerts"]
    cols = st.columns(5)
    cols[0].metric("High alerts", counts.get("HIGH", 0))
    cols[1].metric("Medium alerts", counts.get("MEDIUM", 0))
    cols[2].metric("Low alerts", counts.get("LOW", 0))
    cols[3].metric("Events (24h)", data["events_last_24h"])
    cols[4].metric("Active missions", data["active_missions"])
    if data["interrupted_missions"]:
        st.warning(
            f"{data['interrupted_missions']} interrupted mission(s) may need a recovery sortie."
        )

    st.subheader("Fleet")
    if data["drones"]:
        st.dataframe(
            pd.DataFrame(data["drones"]).drop(columns=["id"]), hide_index=True, width="stretch"
        )
    st.subheader("Latest active alerts")
    if not data["recent_alerts"]:
        st.success("No active alerts.")
    for a in data["recent_alerts"]:
        st.markdown(
            f"**{PRIORITY_BADGE[a['priority']]}** · {a['title']} · `{a['status']}` · "
            f"{a['created_at'][:19]}Z"
        )


def alerts_page(pid: str) -> None:
    f1, f2, f3 = st.columns(3)
    priority = f1.selectbox("Priority", ["", "HIGH", "MEDIUM", "LOW"])
    status = f2.selectbox(
        "Status", ["", "open", "acknowledged", "escalated", "resolved", "suppressed"]
    )
    active_only = f3.toggle("Active only", value=True)
    alerts = client().alerts(
        pid, priority=priority or None, status=status or None, active_only=active_only
    )
    if not alerts:
        st.info("No alerts match these filters.")
        return
    table = pd.DataFrame(alerts)[
        [
            "priority",
            "status",
            "title",
            "confidence",
            "occurrence_count",
            "escalation_level",
            "created_at",
        ]
    ]
    st.dataframe(table, hide_index=True, width="stretch")
    choice = st.selectbox(
        "Open alert",
        alerts,
        format_func=lambda a: f"{a['priority']} · {a['title']} ({a['id'][:8]})",
    )
    alert_detail(pid, choice["id"])


def alert_detail(pid: str, aid: str) -> None:
    a = client().alert(pid, aid)
    st.subheader(f"{PRIORITY_BADGE[a['priority']]} — {a['title']}")
    left, right = st.columns([3, 2])
    with left:
        st.markdown(f"**Description:** {a['description']}")
        st.markdown(f"**Why:** {a['reason']}")
        st.markdown(f"**Recommended action:** {a['recommended_action']}")
        st.caption(
            f"Status `{a['status']}` · classification {a.get('classification') or '—'} · "
            f"confidence {a['confidence']:.2f} · seen {a['occurrence_count']}× · "
            f"escalation level {a['escalation_level']} · notifications sent "
            f"{a['notifications']['sent']}, failed {a['notifications']['failed']}"
        )
        if a["telemetry_snapshot"]:
            with st.expander("Drone telemetry at the time"):
                st.json(a["telemetry_snapshot"])
        with st.expander("History", expanded=False):
            st.dataframe(
                pd.DataFrame(a["history"])[["time", "action", "actor", "details"]], hide_index=True
            )
    with right:
        images = [e for e in a["evidence"] if e["available"]][:4]
        for ev in images:
            show_evidence(ev["url"], caption=ev["captured_at"])
        if not images:
            st.caption("No stored evidence images.")

    if a["status"] in ("resolved", "suppressed"):
        st.info(f"Closed by {a.get('resolved_by')}: {a.get('resolution_note')}")
        return
    if not can("reviewer", "operator", "admin"):
        st.caption("Your role can view alerts but not act on them.")
        return
    note = st.text_input("Note / reason", key=f"note-{aid}")
    b1, b2, b3, b4 = st.columns(4)
    if a["status"] != "acknowledged" and b1.button("Acknowledge", key=f"ack-{aid}"):
        run_action(
            lambda: client().alert_action(pid, aid, "acknowledge", note=note or None),
            "Acknowledged",
        )
    if b2.button("Resolve", key=f"res-{aid}"):
        run_action(lambda: client().alert_action(pid, aid, "resolve", note=note), "Resolved")
    corrected = b3.selectbox(
        "Correct label", ["", *LABELS], key=f"lbl-{aid}", label_visibility="collapsed"
    )
    if b3.button("False positive", key=f"sup-{aid}"):
        run_action(
            lambda: client().alert_action(
                pid, aid, "suppress", note=note, corrected_label=corrected or None
            ),
            "Suppressed",
        )
    if can("operator", "admin") and b4.button("Escalate", key=f"esc-{aid}", type="primary"):
        run_action(lambda: client().alert_action(pid, aid, "escalate", reason=note), "Escalated")


@st.fragment(run_every=REFRESH_SEC)
@guarded
def drones_page(pid: str) -> None:
    st.caption("All drones in this build are **simulated**; no real aircraft is controlled.")
    for report in client().drones(pid):
        d, tel, assess = report["drone"], report["latest_telemetry"], report["assessment"]
        with st.container(border=True):
            st.markdown(
                f"### {d['callsign']} · `{d['status']}`"
                + (" · ✈️ flying" if report["flying"] else "")
            )
            if tel is None:
                st.warning("No telemetry received yet.")
                continue
            c = st.columns(4)
            c[0].metric("Battery", f"{tel['battery_pct']:.1f}%")
            c[1].metric("Altitude", f"{tel['altitude_m']:.0f} m")
            c[2].metric(
                "Can keep patrolling",
                f"{assess['continue_for_sec'] / 60:.1f} min" if assess else "—",
            )
            c[3].metric(
                "GPS / link",
                f"{ok(tel['gps_fix'])} / {ok(tel['connectivity_ok'])}",
            )
            if assess:
                enough = (
                    "yes"
                    if assess["battery_sufficient"]
                    else f"no (short {assess['deficit_sec']:.0f}s)"
                )
                st.markdown(
                    f"**Safety action:** `{assess['action']}` · "
                    f"**Battery covers remaining patrol:** {enough} · "
                    f"**Return home by:** {assess['rth_due_at'][11:19]}Z · "
                    f"**Another drone needed:** {yes_no(assess['needs_additional_drone'])}"
                )
                for reason in assess["reasons"] + assess["warnings"]:
                    st.caption(f"• {reason}")
            st.map(pd.DataFrame([{"lat": tel["lat"], "lon": tel["lon"]}]), zoom=16, height=200)


def missions_page(pid: str, prop: dict[str, Any]) -> None:
    if can("operator", "admin"):
        with st.expander("Plan a patrol", expanded=False):
            drones = client().drones(pid)
            if not drones:
                st.info("No drones registered for this property.")
            else:
                drone = st.selectbox("Drone", drones, format_func=lambda r: r["drone"]["callsign"])
                trigger = st.selectbox("Trigger", ["scheduled", "event", "manual"])
                zones = st.multiselect(
                    "Zones (empty = all by policy)", prop["zones"], format_func=lambda z: z["name"]
                )
                if st.button("Plan & safety-check", type="primary"):
                    try:
                        planned = client().plan_mission(
                            pid, drone["drone"]["id"], trigger, [z["id"] for z in zones]
                        )
                        summary = planned["mission"]["plan_summary"] or {}
                        if planned["can_be_approved"]:
                            st.success(
                                f"Mission planned: {summary.get('estimated_distance_m', 0):.0f} m, "
                                f"~{summary.get('estimated_duration_sec', 0) / 60:.1f} min. "
                                "Review it below and approve to fly."
                            )
                        else:
                            st.error("Plan failed pre-flight safety checks and cannot be approved:")
                            for violation in planned["safety"]["violations"]:
                                st.markdown(f"- {violation}")
                        for warning in planned["safety"]["warnings"] + summary.get("notes", []):
                            st.warning(warning)
                    except ApiError as exc:
                        st.error(exc.detail)

    missions = client().missions(pid)
    if not missions:
        st.info("No missions yet.")
        return
    st.dataframe(
        pd.DataFrame(missions)[
            [
                "status",
                "trigger_type",
                "waypoint_count",
                "completed_waypoints",
                "running",
                "created_at",
            ]
        ],
        hide_index=True,
        width="stretch",
    )
    m = st.selectbox(
        "Open mission",
        missions,
        format_func=lambda m: f"{m['status']} · {m['created_at'][:19]} ({m['id'][:8]})",
    )
    mission_detail(pid, m["id"])


@st.fragment(run_every=REFRESH_SEC)
@guarded
def mission_detail(pid: str, mid: str) -> None:
    m = client().mission(pid, mid)
    plan = m.get("plan_summary") or {}
    safety = plan.get("safety", {})
    if plan:
        st.markdown(
            f"**Plan:** {plan.get('estimated_distance_m', 0):.0f} m, "
            f"~{plan.get('estimated_duration_sec', 0) / 60:.1f} min · pre-flight safety: "
            + (
                "passed"
                if safety.get("approved")
                else "**failed** — " + "; ".join(safety.get("violations", []))
            )
        )
    st.caption(
        f"Status `{m['status']}` · waypoints {m['completed_waypoints']}/{len(m['waypoints'])} · "
        f"approved by {m.get('approved_by') or '—'}"
        + (f" · interrupted: {m['interruption_reason']}" if m.get("interruption_reason") else "")
    )
    if m["track"]:
        flight = client().mission_flight(pid, mid)
        battery, health = flight["battery"], flight["health"]
        cols = st.columns(4)
        cols[0].metric("Flight time", f"{flight['flight_duration_sec'] / 60:.1f} min")
        cols[1].metric("Distance", f"{flight['distance_m']:.0f} m")
        cols[2].metric(
            "Battery used", f"{battery['used_pct']:.1f}%", f"min {battery['min_pct']:.1f}%"
        )
        cols[3].metric(
            "GPS / link loss", f"{health['gps_lost_samples']} / {health['link_lost_samples']} s"
        )
        if health["warnings"]:
            st.warning("Flight-controller warnings: " + ", ".join(health["warnings"]))
        track = pd.DataFrame(m["track"])
        st.map(track[["lat", "lon"]], height=280)
        st.line_chart(track.set_index("time")[["battery_pct"]], height=180)
    if not can("operator", "admin"):
        return
    c = st.columns(4)
    if m["status"] == "planned" and c[0].button("Approve", key=f"apv-{mid}", type="primary"):
        run_action(lambda: client().mission_action(pid, mid, "approve"), "Mission approved")
    if (
        m["status"] == "approved"
        and not m["running"]
        and c[1].button("Launch (simulated)", key=f"go-{mid}")
    ):
        run_action(lambda: client().mission_action(pid, mid, "start"), "Mission launched")
    if m["status"] in ("planned", "approved", "active") and c[2].button("Abort", key=f"abt-{mid}"):
        run_action(
            lambda: client().mission_action(pid, mid, "abort", reason="Aborted from dashboard"),
            "Abort requested",
        )
    if m["status"] == "interrupted" and c[3].button("Plan recovery", key=f"rsm-{mid}"):
        run_action(lambda: client().mission_action(pid, mid, "resume"), "Recovery mission planned")


def events_page(pid: str, prop: dict[str, Any]) -> None:
    zones = {z["id"]: z["name"] for z in prop["zones"]}
    zone = st.selectbox("Zone", ["", *zones], format_func=lambda z: zones.get(z, "All zones"))
    events = client().events(pid, zone_id=zone or None, limit=200)
    if not events:
        st.info("No activity events.")
        return
    rows = [
        {
            "time": e["start_time"][:19],
            "zone": zones.get(e["zone_id"], "?"),
            "object": e["object_class"],
            "activity": e["activity_type"],
            "duration_s": round(e["duration_sec"]),
            "label": (e["classification"] or {}).get("human_override_label")
            or (e["classification"] or {}).get("classification"),
            "verified": (e["classification"] or {}).get("human_verified", False),
        }
        for e in events
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    e = st.selectbox(
        "Inspect event",
        events,
        format_func=lambda e: f"{e['start_time'][:19]} · {e['object_class']} · {e['id'][:8]}",
    )
    cls = e["classification"]
    if cls:
        st.markdown(f"**{cls['classification']}** ({cls['confidence']:.2f}) — {cls['explanation']}")
    for ev in e["evidence"][:3]:
        show_evidence(ev["url"], width=360)
    if cls and can("reviewer", "operator", "admin"):
        label = st.selectbox("Verify as", ["(confirm as is)", *LABELS], key=f"v-{e['id']}")
        if st.button("Record review"):
            run_action(
                lambda: client().review_classification(
                    pid, cls["id"], None if label.startswith("(") else label
                ),
                "Review recorded",
            )


def notifications_page() -> None:
    unread_only = st.toggle("Unread only")
    notes = client().notifications(unread_only=unread_only)
    if not notes:
        st.info("No notifications.")
    for n in notes:
        with st.container(border=True):
            st.markdown(f"**{n['title']}**" + ("" if n["read_at"] else " · 🆕"))
            st.text(n["body"])
            if not n["read_at"] and st.button("Mark read", key=f"r-{n['id']}"):
                run_action(lambda nid=n["id"]: client().mark_read(nid), "Marked read")

    st.subheader("My delivery preferences")
    st.caption(
        "No preferences = in-app notification for every alert. "
        "Email and webhook need server configuration."
    )
    current = pd.DataFrame(
        client().preferences() or [],
        columns=["channel", "target", "min_priority", "notify_on_escalation", "enabled"],
    )
    edited = st.data_editor(
        current,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        column_config={
            "channel": st.column_config.SelectboxColumn(
                options=["in_app", "email", "webhook"], required=True
            ),
            "min_priority": st.column_config.SelectboxColumn(
                options=["LOW", "MEDIUM", "HIGH"], default="LOW"
            ),
            "notify_on_escalation": st.column_config.CheckboxColumn(default=True),
            "enabled": st.column_config.CheckboxColumn(default=True),
        },
    )
    if st.button("Save preferences"):
        prefs = [
            {k: (None if pd.isna(v) else v) for k, v in row.items()}
            for row in edited.to_dict("records")
            if row.get("channel")
        ]
        run_action(lambda: client().save_preferences(prefs), "Preferences saved")


PERIODS = {
    "Today": "today",
    "Yesterday": "yesterday",
    "This week": "this_week",
    "Last week": "last_week",
    "This month": "this_month",
    "Last month": "last_month",
    "A specific day": "date",
    "Custom dates": "custom",
}


def range_picker(key: str) -> dict[str, str]:
    """Period selector returning API range arguments (dates are property-local)."""
    choice = st.selectbox("Period", list(PERIODS), key=f"{key}-period")
    period = PERIODS[choice]
    if period == "date":
        return {"on": st.date_input("Day", key=f"{key}-day").isoformat()}
    if period == "custom":
        c1, c2 = st.columns(2)
        start = c1.date_input("From", key=f"{key}-from")
        end = c2.date_input("To (inclusive)", key=f"{key}-to")
        return {"start": start.isoformat(), "end": end.isoformat()}
    return {"period": period}


def reports_page(pid: str) -> None:
    st.caption(
        "Every figure is computed from stored records by the reporting service; "
        "times and dates use the property's timezone."
    )
    args = range_picker("report")
    tab_report, tab_compare, tab_breakdown = st.tabs(["Report", "Compare", "Breakdown"])
    with tab_report:
        text = client().report(pid, fmt="markdown", **args)
        st.markdown(text)
        st.download_button("Download (Markdown)", text, file_name="report.md", mime="text/markdown")
    with tab_compare:
        st.caption("Compared with the period immediately before (e.g. today vs yesterday).")
        st.markdown(client().compare(pid, fmt="markdown", **args))
    with tab_breakdown:
        dim = st.selectbox(
            "Group by",
            ["local_hour", "zone", "object_class", "activity_type", "label", "local_date"],
        )
        data = client().activity_summary(pid, [dim], **args)
        if not data["groups"]:
            st.info("No activity in this period.")
            return
        frame = pd.DataFrame(
            [
                {dim: g["key"][dim], "events": g["events"], "avg dwell (s)": g["avg_dwell_sec"]}
                for g in data["groups"]
            ]
        ).sort_values(dim)
        st.bar_chart(frame.set_index(dim)[["events"]], height=260)
        st.dataframe(frame, hide_index=True, width="stretch")


def assistant_page(pid: str) -> None:
    chats = st.session_state.setdefault("assistant", {})
    chat = chats.setdefault(pid, {"conversation_id": None, "messages": [], "pending": None})
    st.caption(
        "Answers come from the surveillance agent using only stored records. It can propose "
        "patrols and ask for approval, but it never flies drones or changes alerts."
    )
    if st.button("New conversation"):
        chats[pid] = {"conversation_id": None, "messages": [], "pending": None}
        st.rerun()
    for msg in chat["messages"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["text"])
            if msg.get("steps"):
                st.caption(" · ".join(msg["steps"]))

    def handle(reply: dict[str, Any]) -> None:
        chat["conversation_id"] = reply["conversation_id"]
        chat["pending"] = reply["pending_approval"]
        text = reply["answer"] or (
            "The assistant is waiting for your decision below."
            if reply["status"] == "awaiting_approval"
            else "_No answer was produced._"
        )
        chat["messages"].append({"role": "assistant", "text": text, "steps": reply["steps"]})

    if chat["pending"]:
        with st.container(border=True):
            st.markdown("**Approval requested**")
            for req in chat["pending"]["requests"]:
                st.markdown(f"- {req.get('action_summary')}  \n  _Reason:_ {req.get('reason')}")
            st.caption(
                "Approving records consent only. The action itself is still carried out "
                "in this dashboard by an authorised person."
            )
            note = st.text_input("Note (optional)", key=f"note-{pid}")
            c1, c2 = st.columns(2)
            if can("operator", "admin") and c1.button("Approve", type="primary"):
                run_action(
                    lambda: handle(client().decide(pid, chat["conversation_id"], True, note)),
                    "Approved",
                )
            if c2.button("Reject"):
                run_action(
                    lambda: handle(client().decide(pid, chat["conversation_id"], False, note)),
                    "Rejected",
                )
        return

    question = st.chat_input("Ask about activity, alerts, drones or patrols…")
    if question:
        chat["messages"].append({"role": "user", "text": question})
        with st.spinner("Thinking…"):
            try:
                handle(client().ask(pid, question, chat["conversation_id"]))
            except ApiError as exc:
                if exc.status_code == 401:
                    report_api_error(exc)
                chat["messages"].append({"role": "assistant", "text": f"⚠️ {exc.detail}"})
        st.rerun()


# ---------------------------------------------------------------------- shell


def main() -> None:
    st.set_page_config(page_title="Surveillance Operations", page_icon="🛰️", layout="wide")
    if "user" not in st.session_state:
        login_page()
        return
    user = st.session_state.user
    try:
        properties = client().properties()
    except ApiError as exc:
        report_api_error(exc)
        if st.button("Retry"):
            st.rerun()
        return
    with st.sidebar:
        st.markdown(f"Signed in as **{user['username']}** (`{user['role']}`)")
        if not properties:
            st.warning("You have no property access.")
            return
        prop_summary = st.selectbox("Property", properties, format_func=lambda p: p["name"])
        page = st.radio(
            "View",
            [
                "Overview",
                "Alerts",
                "Drones",
                "Missions",
                "Events & evidence",
                "Reports",
                "Assistant",
                "Notifications",
            ],
        )
        if st.button("Sign out"):
            st.session_state.clear()
            st.rerun()
    pid = prop_summary["id"]
    try:
        prop = client().property(pid)
        st.title(f"{prop['name']} — {page}")
        if page == "Overview":
            overview_page(pid)
        elif page == "Alerts":
            alerts_page(pid)
        elif page == "Drones":
            drones_page(pid)
        elif page == "Missions":
            missions_page(pid, prop)
        elif page == "Events & evidence":
            events_page(pid, prop)
        elif page == "Reports":
            reports_page(pid)
        elif page == "Assistant":
            assistant_page(pid)
        else:
            notifications_page()
    except ApiError as exc:
        report_api_error(exc)


main()
