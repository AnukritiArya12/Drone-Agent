---
name: vision-activity-analysis
description: Exhaustive start-to-end manual for privacy-masked video ingestion, configurable frame sampling, YOLO/blob detection without facial recognition, pseudonymous tracking, HUD OCR telemetry separation, and temporal activity event extraction.
---

# Computer Vision & Activity Extraction Manual

## 1. Purpose & Scope
This skill teaches `vision_activity_agent` **how** the visual intelligence pipeline turns raw video streams or `.mp4` files into privacy-compliant keyframes, detections, and temporal `ActivityEvent` records.

## 2. Start-to-End Visual Processing Workflow

### Step 1: Privacy Masking (Before Detection & Storage)
1. Load any configured `privacy_mask` polygon for the `MonitoringZone`.
2. Apply `PrivacyMasker.apply(frame)` to black out neighboring properties, public roads, or unrelated areas **before** running `ObjectDetector` or saving keyframes.
3. Verify `MediaAsset.privacy_masked == True` on every persisted keyframe.

### Step 2: Storage-Efficient Frame Sampling
1. `VideoIngestor(sample_fps=1.0)` reads the video stream and yields `SampledFrame(frame_index, timestamp, image)` in memory.
2. **Storage Rule:** Never write every raw frame to disk as a full-size image.
3. Only when `ObjectDetector.detect(masked_frame)` returns ≥ 1 detection above confidence threshold:
   - Encode the masked frame as JPEG (`encode_keyframe_jpg`).
   - Save via `LocalMediaStore.save_bytes()` under `{property_id}/{YYYY}/{MM}/{DD}/{mission_id}/kf_{frame_index:06d}.jpg`.
   - Record a `MediaAsset` row with `retention_until = timestamp + retention_days`.

### Step 3: Object Detection & Confidence Filtering
1. Supported classes: `car`, `motorcycle`, `truck`, `other_vehicle`, `person`, `animal`, `building`.
2. Record exact `confidence` (`0.0` to `1.0`) and `bbox` (`[x1, y1, x2, y2]`) in `detected_objects`.
3. **Strict Privacy & Ethics Rules:**
   - **NO** facial recognition.
   - **NO** inferring personal identity, age, gender, ethnicity, or malicious intent from appearance.
   - Low-confidence detections must remain flagged for human verification rather than assumed accurate.

### Step 4: Pseudonymous Multi-Object Tracking
1. `PseudonymousTracker` matches detections across sampled frames using IoU (`>= 0.2`) and centroid proximity (`<= 90 px`) within the same `object_class`.
2. Assign temporary session IDs (`trk-0001`, `trk-0002`, ...).
3. **Cross-Session Rule:** Never assume visually similar vehicles in two different missions/videos are the same physical vehicle unless corroborated by sufficient non-PII evidence.

### Step 5: Telemetry Overlay OCR Separation
1. When visible HUD text is present, `TelemetryOverlayReader` extracts `altitude_m`, `battery_pct`, `lat`, `lon`.
2. Store in `DetectedObject.ocr_telemetry` with `ocr_source="rapidocr_overlay"` and `ocr_confidence`.
3. **Separation Rule:** Never overwrite or mix `ocr_telemetry` into real flight-controller `drone_telemetry`.

### Step 6: Temporal Activity State Machine
Convert each `TrackState` into an `ActivityEvent` (`activity_events` table):
- **`stationary`:** Object displacement `<= 12 px` over track lifetime, `duration_sec < stationary_loiter_sec`.
- **`loitering`:** Object displacement `<= 12 px` and `duration_sec >= stationary_loiter_sec`.
- **`transit`:** Object moving across the zone with computed `direction_deg` (`0°–360°`).
- **`entry` / `exit` / `zone_crossing`:** Track crosses zone boundary polygons.
- Link `evidence_media_ids` to the saved `MediaAsset` keyframes.
