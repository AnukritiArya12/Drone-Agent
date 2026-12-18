---
name: drone-operations-safety
description: Exhaustive start-to-end manual for 1 Hz drone telemetry monitoring, remaining flight-time estimation, battery sufficiency checks, deterministic Return-to-Home (RTH) triggers, multi-drone handoff evaluation, and fail-safe handling.
---

# Drone Operations, Telemetry & Deterministic Safety Manual

## 1. Purpose & Scope
This skill teaches `drone_operations_agent` **how** to monitor live drone telemetry (captured at ~1 Hz), answer the 4 mandatory endurance/handoff questions, and enforce deterministic Return-to-Home (RTH) and fail-safe rules.

## 2. Required Telemetry Fields
When you call `get_latest_drone_telemetry(property_id)`, inspect every field of `latest_telemetry`:
- **Identity:** `drone_id`, `mission_id`
- **Kinematics:** `lat`, `lon`, `altitude_m`, `speed_mps`, `heading_deg`
- **Power & Dock:** `battery_pct`, `est_remaining_sec`, `flight_duration_sec`, `charging_state` (`charging` | `discharging` | `full`), `docking_state` (`docked` | `undocked`)
- **Health & Links:** `camera_ok`, `connectivity_ok`, `gps_fix`, `warnings` (list of active flight-controller warnings)

## 3. Start-to-End Operational Evaluation Procedure

`get_latest_drone_telemetry(property_id, drone_id?)` returns, per drone, the latest telemetry
and an `assessment` computed by the deterministic `SafetyValidator`. Report these values; do
not recompute them.

### Step 1: Required Action (Highest Priority)
Read `assessment.action` and `assessment.reasons`:
- `land_immediately`: GPS fix lost, or not enough energy left to reach home.
- `return_to_home`: battery at/below `min_rth_battery_pct`, connectivity lost, camera fault,
  flight-controller warnings, outside the geofence, or energy reserve reached.
- `continue`: no rule fired.
- `grounded`: the drone is docked.
The mission supervisor has already sent these commands automatically. You report them; you
never issue flight commands.

### Step 2: The 4 Mandatory Operational Answers
1. **How long can it continue?** `continue_for_sec`, which is usable flight time minus the time
   needed to fly home.
2. **Is the battery sufficient for the remaining patrol?** `battery_sufficient`; if false,
   report `INSUFFICIENT (deficit = deficit_sec s)`.
3. **When must it return?** `rth_due_at`. If `continue_for_sec` is 0, say `RETURN IMMEDIATELY`.
4. **Is another drone required?** `needs_additional_drone`; if true, list `standby_drone_ids`,
   or say no charged standby drone is available.

### Step 3: Missions and Approvals
- Use `list_patrol_missions` for progress (`completed_waypoints` / `waypoint_count`) and
  `interruption_reason`.
- Manual launches, aborts, and recovery missions are human decisions. Use
  `request_human_approval` to ask; never claim an action was taken.

## 4. Edge Cases & Failure Modes
- **No telemetry received yet (`latest_telemetry is None`):** Report `"Telemetry unavailable for drone <id>"` and mark status unknown; do not assume battery is full.
- **Stale telemetry:** `assessment.warnings` contains `TELEMETRY_STALE` when the last sample is more than 10 seconds old. Report it and treat link health as degraded.
