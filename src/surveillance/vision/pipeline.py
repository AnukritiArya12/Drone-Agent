"""End-to-end Visual Intelligence Pipeline (Video -> Mask -> Detect -> Track -> Activity)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from surveillance.db.repositories.event_repo import EventRepository
from surveillance.schemas.vision import (
    ActivityEvent,
    ActivityType,
    DetectedObject,
    MediaAsset,
    MediaType,
)
from surveillance.storage.media_store import MediaStore
from surveillance.vision.detector import ObjectDetector
from surveillance.vision.ingestor import VideoIngestor
from surveillance.vision.ocr import TelemetryOverlayReader
from surveillance.vision.privacy import PrivacyMasker
from surveillance.vision.tracker import PseudonymousTracker, TrackState


class VisualIntelligencePipeline:
    """Processes recorded video into privacy-masked keyframes, detections, and activity events."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        media_store: MediaStore,
        detector: ObjectDetector,
        privacy_masker: PrivacyMasker | None = None,
        ocr_reader: TelemetryOverlayReader | None = None,
        sample_fps: float = 1.0,
        stationary_loiter_sec: float = 10.0,
    ) -> None:
        self.event_repo = EventRepository(conn)
        self.media_store = media_store
        self.detector = detector
        self.privacy_masker = privacy_masker or PrivacyMasker()
        self.ocr_reader = ocr_reader
        self.ingestor = VideoIngestor(sample_fps=sample_fps)
        self.stationary_loiter_sec = stationary_loiter_sec

    def process_video(
        self,
        video_path: Path | str,
        property_id: UUID,
        zone_id: UUID,
        mission_id: UUID | None = None,
        drone_id: UUID | None = None,
        start_time: datetime | None = None,
        retention_days: int = 30,
    ) -> dict[str, list]:
        """Process a video file and persist event-linked keyframes, detections, and activities."""
        tracker = PseudonymousTracker()
        saved_assets: list[MediaAsset] = []
        saved_detections: list[DetectedObject] = []
        track_first_asset: dict[str, UUID] = {}

        for sampled in self.ingestor.sample_video(video_path, start_time=start_time):
            masked_frame = self.privacy_masker.apply(sampled.image)
            raw_dets = self.detector.detect(masked_frame)
            if not raw_dets:
                tracker.update([], sampled.timestamp)
                continue

            tracks = tracker.update(raw_dets, sampled.timestamp)
            ocr_res = self.ocr_reader.read_overlay(masked_frame) if self.ocr_reader else None

            # Persist one event-linked keyframe per frame that has detections
            jpg_bytes = self.ingestor.encode_keyframe_jpg(masked_frame)
            filename = f"kf_{sampled.frame_index:06d}.jpg"
            uri = self.media_store.save_bytes(
                property_id=property_id,
                mission_id=mission_id,
                filename=filename,
                data=jpg_bytes,
                timestamp=sampled.timestamp,
            )
            asset = self.event_repo.add_media_asset(
                MediaAsset(
                    id=uuid4(),
                    property_id=property_id,
                    zone_id=zone_id,
                    drone_id=drone_id,
                    mission_id=mission_id,
                    media_type=MediaType.KEYFRAME,
                    storage_uri=uri,
                    start_time=sampled.timestamp,
                    privacy_masked=True,
                    processing_status="processed",
                    retention_until=sampled.timestamp + timedelta(days=retention_days),
                )
            )
            saved_assets.append(asset)

            for trk in tracks:
                track_first_asset.setdefault(trk.track_id, asset.id)
                det_record = self.event_repo.add_detected_object(
                    DetectedObject(
                        media_asset_id=asset.id,
                        frame_timestamp=sampled.timestamp,
                        track_id=trk.track_id,
                        object_class=trk.object_class,
                        confidence=round(trk.confidence, 3),
                        bbox=trk.bbox,
                        ocr_telemetry=ocr_res.parsed if ocr_res else None,
                        ocr_source=ocr_res.source if ocr_res else None,
                        ocr_confidence=ocr_res.confidence if ocr_res else None,
                    )
                )
                saved_detections.append(det_record)

        # Convert completed tracks into temporal ActivityEvents
        all_tracks = tracker.flush_all()
        saved_events: list[ActivityEvent] = []
        for trk in all_tracks:
            activity_type = self._classify_track_activity(trk)
            media_id = track_first_asset.get(trk.track_id)
            evt = self.event_repo.add_activity_event(
                ActivityEvent(
                    property_id=property_id,
                    zone_id=zone_id,
                    mission_id=mission_id,
                    track_id=trk.track_id,
                    object_class=trk.object_class,
                    activity_type=activity_type,
                    start_time=trk.first_seen,
                    end_time=trk.last_seen,
                    duration_sec=round(trk.duration_sec, 2),
                    direction_deg=(
                        round(trk.direction_deg, 1) if trk.direction_deg is not None else None
                    ),
                    evidence_media_ids=[media_id] if media_id else [],
                    confidence=round(trk.confidence, 3),
                )
            )
            saved_events.append(evt)

        return {
            "media_assets": saved_assets,
            "detected_objects": saved_detections,
            "activity_events": saved_events,
        }

    def _classify_track_activity(self, trk: TrackState) -> ActivityType:
        if trk.is_stationary():
            if trk.duration_sec >= self.stationary_loiter_sec:
                return ActivityType.LOITERING
            return ActivityType.STATIONARY
        return ActivityType.TRANSIT
