"""Markdown rendering of reports and comparisons (formatting only; no new numbers)."""

from __future__ import annotations

from typing import Any


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f} min"


def _change(row: dict[str, Any]) -> str:
    if row["change"] == 0:
        return f"{row['current']} vs {row['previous']} (no change)"
    sign = "+" if row["change"] > 0 else ""
    pct = "new" if row["change_pct"] is None else f"{sign}{row['change_pct']}%"
    return f"{row['current']} vs {row['previous']} ({sign}{row['change']}, {pct})"


def render_report_markdown(report: dict[str, Any]) -> str:
    prop, period = report["property"], report["period"]
    act, alerts, patrols = report["activity"], report["alerts"], report["patrols"]
    lines = [
        f"# {prop['name']} — activity report",
        f"**Period:** {period['label']} · {period['start_local']} to {period['end_local']} "
        f"({prop['timezone']})" + (" · *in progress*" if period["in_progress"] else ""),
        "",
        "## 1. Summary",
        f"- Activity events: **{act['total_events']}** "
        f"(average dwell {act['avg_dwell_sec']:.0f}s, longest {act['max_dwell_sec']:.0f}s)",
        "- By classification: " + ", ".join(f"{k} {v}" for k, v in act["by_label"].items() if v)
        if act["total_events"]
        else "- No activity events were recorded in this period.",
        f"- Alerts created: **{alerts['created_in_period']}** "
        f"(HIGH {alerts['by_priority']['HIGH']}, MEDIUM {alerts['by_priority']['MEDIUM']}, "
        f"LOW {alerts['by_priority']['LOW']})",
        f"- Patrol missions: {patrols['missions_created']} created, {patrols['flown']} flown, "
        f"{len(patrols['interrupted'])} interrupted",
        "",
        "## 2. Activity by zone",
    ]
    if act["by_zone"]:
        lines += ["| Zone | Events | Not normal | Avg dwell |", "| --- | --- | --- | --- |"]
        lines += [
            f"| {z['zone']} | {z['events']} | {z['not_normal']} | {z['avg_dwell_sec']:.0f}s |"
            for z in act["by_zone"]
        ]
    else:
        lines.append("No activity recorded.")

    lines += ["", "## 3. Notable events"]
    if act["notable_events"]:
        for e in act["notable_events"]:
            verified = " (human-verified)" if e["human_verified"] else ""
            lines.append(
                f"- **{e['label']}**{verified} · {e['time_local']} · {e['zone']} · "
                f"{e['object_class']} {e['activity_type']} for {e['duration_sec']:.0f}s · "
                f"confidence {e['confidence']:.2f} · event `{e['event_id']}`"
            )
    else:
        lines.append("No events above NORMAL.")

    lines += ["", "## 4. Alerts"]
    status = ", ".join(f"{k} {v}" for k, v in alerts["by_current_status"].items()) or "none"
    lines.append(f"Current status of this period's alerts: {status}.")
    active = alerts["active_now_by_priority"]
    lines.append(
        f"Active right now (any period): HIGH {active['HIGH']}, MEDIUM {active['MEDIUM']}, "
        f"LOW {active['LOW']}."
    )
    for a in alerts["listed"]:
        lines.append(
            f"- **{a['priority']}** `{a['status']}` · {a['created_local']} · {a['title']} — "
            f"{a['reason']} (seen {a['occurrence_count']}×) · alert `{a['alert_id']}`"
        )

    lines += [
        "",
        "## 5. Patrols and drones",
        f"Flight time {_minutes(patrols['total_flight_sec'])}, distance "
        f"{patrols['total_distance_m'] / 1000:.2f} km (simulated drones).",
    ]
    for m in patrols["interrupted"]:
        lines.append(
            f"- Interrupted `{m['mission_id']}` after {m['waypoints_completed']}/"
            f"{m['waypoint_count']} waypoints: {m['reason']}"
        )
    for d in report["drones"]:
        battery = "no telemetry" if d["battery_pct"] is None else f"{d['battery_pct']}%"
        lines.append(f"- {d['callsign']}: `{d['status']}`, battery {battery} (now)")

    lines += ["", "## 6. Evidence"]
    ev = report["evidence"]
    lines.append(
        f"{len(ev['event_ids'])} event(s), {len(ev['alert_ids'])} alert(s) and "
        f"{len(ev['media_ids'])} keyframe(s) are cited above; open them in the dashboard."
    )
    if report["data_notes"]:
        lines += ["", "## Data notes"] + [f"- {n}" for n in report["data_notes"]]
    return "\n".join(lines) + "\n"


def render_comparison_markdown(cmp: dict[str, Any]) -> str:
    cur, prev = cmp["current"], cmp["previous"]
    lines = [
        f"# Comparison: {cur['label']} vs {prev['label']}",
        f"- Events: {_change(cmp['events'])}",
        f"- Average dwell: {cmp['avg_dwell_sec']['current']:.0f}s vs "
        f"{cmp['avg_dwell_sec']['previous']:.0f}s",
        "",
        "| Breakdown | Item | Current vs previous |",
        "| --- | --- | --- |",
    ]
    for section, title in (
        ("by_label", "Classification"),
        ("by_zone", "Zone"),
        ("by_object_class", "Object class"),
        ("alerts_by_priority", "Alerts"),
    ):
        lines += [f"| {title} | {row['key']} | {_change(row)} |" for row in cmp[section]]
    if cmp["data_notes"]:
        lines += ["", *[f"- {n}" for n in cmp["data_notes"]]]
    return "\n".join(lines) + "\n"
