---
name: anomaly-classification
description: Exhaustive start-to-end manual for behavioral analysis, daily/weekly/monthly historical baseline comparisons, 5-class anomaly classification (NORMAL, UNUSUAL, SUSPICIOUS, UNKNOWN, DANGEROUS), fairness guardrails, and human verification/override workflows.
---

# Behavioral Analysis & 5-Class Anomaly Classification Manual

## 1. Purpose & Scope
This skill teaches `behavioral_anomaly_agent` **how** to analyze `ActivityEvent` records over time, compare them against historical patterns, and classify every activity into one of 5 evidence-backed categories.

## 2. The 5 Classification Definitions
1. **`NORMAL`**: Expected activity consistent with historical observations and zone configuration.
2. **`UNUSUAL`**: Differs from established patterns (e.g., 1 indicator such as off-hours transit or elevated dwell time) but does not alone indicate a threat.
3. **`SUSPICIOUS`**: Multiple concerning indicators (`severity_points >= 2`) requiring timely human investigation.
4. **`UNKNOWN`**: Insufficient model confidence (`confidence < 0.45`) or insufficient evidence to classify reliably.
5. **`DANGEROUS`**: Credible, multi-indicator evidence (`severity_points >= 4` AND `confidence >= 0.75`) of an immediate safety or security threat.

## 3. Start-to-End Classification Procedure

### Step 1: Retrieve Event, Zone Rules & Historical Context
1. Call `query_activity_events(property_id, zone_id=...)` to inspect the target `ActivityEvent` and its `evidence_media_ids`.
2. Call `semantic_search_activities(property_id, query_text=...)` to check similar historical narratives in the same zone.
3. Inspect the zone's `zone_type` (`restricted`, `sensitive`, `entry_exit`, `parking`, `general`) and `rules_config` (`quiet_hours`, `forbidden_classes`, `max_dwell_sec`).

### Step 2: Enforce Uncertainty & Fairness Guardrails First
- **Confidence Guard:** If `event.confidence < 0.45`, classify immediately as **`UNKNOWN`**.
  - **Hard Rule:** `UNKNOWN` must NEVER be automatically treated as `SUSPICIOUS` or `DANGEROUS`.
- **New-Object Fairness:** A newly observed vehicle in a `parking`, `entry_exit`, or `general` zone is NOT automatically a threat.
- **No Appearance Bias:** Never infer malicious intent from vehicle/person appearance alone.

### Step 3: Compute Rule & Baseline Severity Points
Evaluate each factor deterministically and record every hit in `supporting_factors["indicators"]`:
1. **`zone_type == "restricted"`:** `+2` points (*"Activity inside restricted zone"*).
2. **`object_class in rules_config.get("forbidden_classes", [])`:** `+2` points (*"Forbidden class in zone"*).
3. **`start_time.hour` inside `rules_config.get("quiet_hours")`:** `+1` point (*"Observed during configured quiet hours"*).
4. **`duration_sec > rules_config.get("max_dwell_sec")`:** `+1` point (*"Duration exceeds zone max_dwell_sec"*).
5. **`activity_type == "loitering"`:** `+1` point (*"Prolonged stationary/loitering behavior"*).
6. **Historical Baseline Deviation (`daily` / `weekly` / `monthly`):**
   - If `baseline.sample_size >= 3`, compute dwell Z-score:
     $$z_{\text{dwell}} = \frac{\text{duration\_sec} - \text{mean\_dwell\_sec}}{\max(\text{std\_dwell\_sec}, 1.0)}$$
   - If $z_{\text{dwell}} \ge 2.0$: `+1` point (*"Dwell duration deviates significantly from historical baseline"*).

### Step 4: Assign Label & Explainability Payload
- `severity_points == 0` $\rightarrow$ **`NORMAL`**
- `severity_points == 1` $\rightarrow$ **`UNUSUAL`** (single unusual observation never triggers high-priority threat)
- `2 <= severity_points <= 3` $\rightarrow$ **`SUSPICIOUS`**
- `severity_points >= 4` AND `event.confidence >= 0.75` $\rightarrow$ **`DANGEROUS`**
- Always populate `explanation`, `confidence`, `supporting_factors`, and `evidence_media_ids`.

### Step 5: Human Verification & Override
- Allow authorized `reviewer` or `admin` users to verify (`human_verified=True`) or override (`human_override_label`) any classification, recording `verified_by` and an audit log entry.
