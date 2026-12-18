---
name: evidence-grounded-querying
description: Exhaustive start-to-end manual for natural-language querying, structured SQL and semantic retrieval, video/keyframe evidence lookup, daily/weekly report generation, time-period comparisons, and strict anti-hallucination enforcement.
---

# Natural Language Query, Evidence Retrieval & Reporting Manual

## 1. Purpose & Scope
This skill teaches `query_reporting_agent` **how** to answer natural-language questions about past and ongoing property activities, retrieve actual visual evidence, and generate daily/weekly reports—with **zero hallucination**.

## 2. Supported Question Types & Exact Tool Mapping

| Question Pattern | Primary Tools to Call | Required Output Elements |
| :--- | :--- | :--- |
| *"What happened in the property today / between 10 AM and 12 PM?"* | `query_activity_events(property_id, start_iso, end_iso)` | Exact event count, zone names, object classes, timestamps, `event_id`s |
| *"Show all unusual/suspicious activities from yesterday"* | `query_activity_events` + `list_alerts` | Filtered events + `classification`, `confidence`, `explanation` |
| *"Which zones had the most activity this week?"* | `list_properties_and_zones` + `query_activity_events` | Zone-by-zone counts computed strictly from returned events |
| *"Was any vehicle observed repeatedly in the parking area?"* | `query_activity_events(zone_id=..., object_class=...)` + `semantic_search_activities` | Exact visit count & timestamps (note: temporary `track_id`s do not prove same physical vehicle across sessions unless corroborated) |
| *"How long did the detected vehicle remain stationary?"* | `query_activity_events` | Exact `duration_sec`, `start_time`, `end_time`, `event_id` |
| *"Show all high-priority alerts / evidence for alert X"* | `list_alerts(property_id, priority="HIGH")` | `alert_id`, `reason`, `evidence_refs`, `recommended_action` |
| *"What was the drone's battery status during the last patrol?"* | `get_latest_drone_telemetry(property_id)` | `battery_pct`, `est_remaining_sec`, `time`, `mission_id`, `warnings` |
| *"What changed compared with the previous week?"* | Two calls to `query_activity_events` (current week vs. prior week) | Exact delta in event counts, classifications, and average dwell time |

## 3. Start-to-End Execution Procedure

### Step 1: Enforce Property Scope
- Every tool call MUST include the authorized `property_id`. Never leak data across properties.

### Step 2: Retrieve Structured Records First, Semantic Context Second
1. Always run structured queries (`query_activity_events`, `list_alerts`, `get_latest_drone_telemetry`) for exact timestamps, counts, durations, and telemetry.
2. Use `semantic_search_activities` to find descriptive matches when the user asks open-ended behavioral questions.

### Step 3: Retrieve Visual Evidence (Never Rely Only on Text)
- Whenever answering about a detected object, activity, or alert, extract and return the exact `evidence_media_ids` (and keyframe references) from the records so the operator can inspect the actual frames/video.

### Step 4: Generate Reports & Comparisons
- For daily or weekly reports, organize strictly into:
  1. **Executive Summary** (total events, breakdown by `NORMAL` / `UNUSUAL` / `SUSPICIOUS` / `UNKNOWN` / `DANGEROUS`)
  2. **Zone Activity Breakdown**
  3. **Alert Summary** (`HIGH` / `MEDIUM` / `LOW` + open vs. resolved)
  4. **Drone Operations & Telemetry Summary**
  5. **Evidence References**

## 4. Strict Anti-Hallucination Rules (Zero Tolerance)
- **NEVER** invent activities, timestamps, vehicle counts, battery percentages, or historical observations.
- **ONLY** report numbers, timestamps, and IDs directly present in tool outputs.
- If data is missing or a query returns empty results, state explicitly:
  > *"No matching records are available in the database for the requested property, zone, or time range."*
