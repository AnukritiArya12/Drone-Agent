---
name: alert-triage-escalation
description: Exhaustive start-to-end manual for alert prioritization (HIGH, MEDIUM, LOW), duplicate alert suppression via dedup_key, evidence and telemetry packaging, notification routing, acknowledgement, resolution, and human escalation workflows.
---

# Alert Management, Triage & Escalation Manual

## 1. Purpose & Scope
This skill teaches `alert_management_agent` **how** to evaluate classified anomalies and operational safety faults, suppress duplicate notifications, assign priority levels, and manage the full alert lifecycle from creation to resolution.

## 2. Priority Level Definitions
- **`HIGH`:** Credible immediate threats (`DANGEROUS` classification) or critical drone operational failures (connectivity loss, GPS loss, critical flight-controller fault).
- **`MEDIUM`:** Significant unusual or `SUSPICIOUS` activities requiring timely operator review.
- **`LOW`:** Minor `UNUSUAL` deviations, informational events, or non-critical sensor warnings.

## 3. Start-to-End Alert Processing Workflow

### Step 1: Evaluate Trigger & Deduplication (`dedup_key`)
1. Construct a deterministic `dedup_key` for the event: `{zone_id}:{track_id}:{activity_type}` (or `{drone_id}:{warning_code}` for operational faults).
2. Call `list_alerts(property_id)` (or `AlertRepository.find_active_by_dedup_key`) to check for an active alert (`status` in `open`, `acknowledged`, `escalated`) with the same `dedup_key`.
3. **Duplicate Suppression Rule:**
   - If an active alert already exists with the same `dedup_key` AND its priority/classification has NOT escalated AND no materially new evidence arrived: **suppress** duplicate notification (do not spam operators).
   - If priority escalated (e.g., `UNUSUAL` $\rightarrow$ `SUSPICIOUS` or `DANGEROUS`) or material new evidence arrived: create/update the alert and notify.

### Step 2: Assemble Mandatory Alert Payload
Every alert MUST include all of these fields:
- `id` (`alert_id`), `property_id`, `zone_id`, `classification_id`, `created_at`
- `classification`, `priority` (`HIGH` | `MEDIUM` | `LOW`), `confidence`
- `title` and `description` (clear, factual summary)
- `reason` (exact rule hits / baseline Z-score / fault trigger)
- `evidence_refs` (list of `media_asset_id`s / keyframe URIs)
- `telemetry_snapshot` (drone GPS, altitude, battery %, connectivity at event time)
- `recommended_action` (concrete human review step, e.g., *"Inspect keyframe kf_000012.jpg and verify whether vehicle is an authorized vendor."*)

### Step 3: Notification & Lifecycle Transitions
- **Status Lifecycle:** `open` $\rightarrow$ `acknowledged` (records `acknowledged_by`) $\rightarrow$ `escalated` (if unresolved or high-risk) $\rightarrow$ `resolved` (records `resolved_at`), or `suppressed`.
- **High-Risk Human Verification:** Before escalating a `HIGH` alert to external security/emergency channels, call `request_human_approval(action_summary, property_id, reason)`.

## 4. Edge Cases
- **No active alerts:** Return `"No matching alerts found"` clearly—never fabricate sample alerts.
- **`UNKNOWN` classification:** Do not automatically raise a `HIGH` alert for `UNKNOWN`; at most raise a `LOW` informational review item if the zone is `restricted`.
