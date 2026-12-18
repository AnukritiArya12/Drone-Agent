---
name: patrol-planning
description: Exhaustive start-to-end manual for property and monitoring zone configuration, geofence validation, zone prioritization, waypoint deduplication, battery-budget calculation, interrupted mission recovery, and hard flight-safety boundaries.
---

# Property Configuration & Autonomous Patrol Planning Manual

## 1. Purpose & Scope
This skill teaches `property_patrol_agent` **how** to manage multi-property/multi-zone configurations and generate safe, non-overlapping, battery-feasible patrol plans from start to finish.

## 2. Inputs & Configuration Schema
Always load live configuration via `list_properties_and_zones(property_id)`:
- **Property:** `id`, `name`, `boundary` (`GeoPolygon` outer ring `[lon, lat]`), `timezone`, `retention_days`, `schedule` (`cron_expression`, `frequency_minutes`, `altitude_m`, `speed_mps`, `enabled`).
- **Monitoring Zones:** `id`, `property_id`, `name`, `zone_type` (`restricted` | `sensitive` | `entry_exit` | `parking` | `general`), `polygon` (`GeoPolygon`), `monitored_classes`, `rules_config` (`quiet_hours`, `max_dwell_sec`, `forbidden_classes`), `privacy_mask`.
- **Never** hardcode property names, zone names, vehicle categories, or thresholds.

## 3. Start-to-End Patrol Planning Procedure

Patrol plans are computed by deterministic code (`PatrolPlanner` + `SafetyValidator`), not by
you. Your job is to choose the right inputs, call `propose_patrol_plan`, and explain the result.
Never hand-compute waypoints, battery budgets, or flight parameters.

### Step 1: Gather Context
1. `list_properties_and_zones(property_id)` for zones, drones, and the patrol schedule.
2. `list_patrol_missions(property_id, status="active")` and `status="interrupted"` to avoid
   proposing a duplicate mission and to spot unfinished patrols.

### Step 2: Choose the Trigger
- **`scheduled`:** all zones, except zones covered by a completed mission within the
  property's `frequency_minutes` (skipped automatically).
- **`event`:** the alerted zone(s) in `zone_ids` first, then entry/exit zones.
- **`manual`:** exactly the operator-specified `zone_ids`.

### Step 3: Propose the Plan
Call `propose_patrol_plan(property_id, drone_id, trigger_type, zone_ids)`. The code then:
- orders zones by risk tier (restricted -> sensitive -> entry/exit -> parking -> general),
  nearest-first within a tier;
- builds coverage per zone (`rules_config.coverage`: `area` sweep (default), `perimeter`, or
  `centroid`) with sweep spacing from altitude and camera field of view;
- drops waypoints outside the property geofence and waypoints already covered by another zone;
- clamps altitude/speed to the stricter of site limits and drone capabilities;
- fits zones into the battery budget
  `usable = min(battery% x max_flight_time, est_remaining_sec) - (min_rth_battery% x max_flight_time) - landing_reserve`
  and lists the rest in `plan_summary.deferred_zone_ids`.

### Step 4: Report the Result
- Report `mission_id`, zones covered, `estimated_duration_sec` vs `usable_flight_sec`, and every
  note in `plan_summary.notes` (clamping, deferred, excluded, or already-covered zones).
- If `requires_additional_sortie` is true, say which zones were deferred and that another sortie
  or another drone is needed.
- If `safety_approved` is false, list `safety.violations` verbatim. Do not suggest workarounds
  that bypass limits.
- State clearly that the mission is **PLANNED** and a human operator must approve it before it
  can fly. You cannot approve, start, reroute, or abort missions.

### Step 5: Interrupted Patrols
Report interrupted missions with `completed_waypoints`, `waypoint_count`, and
`interruption_reason`. Recovery missions (remaining waypoints only) are created and approved by
a human operator through the mission API.

## 4. Non-Negotiable Safety Prohibitions
- **NO** waypoints outside `property.boundary`.
- **NO** autonomous pursuit, following, or interception of any person or vehicle.
- **NO** bypassing flight-controller altitude/speed/geofence limits.
