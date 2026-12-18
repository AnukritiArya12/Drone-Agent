"""Pseudonymous multi-object tracker (temporary session track IDs, no identity inference)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from surveillance.vision.detector import RawDetection


def _iou(box_a: list[float], box_b: list[float]) -> float:
    ax1, ay1, ax2, ay2 = box_a
    bx1, by1, bx2, by2 = box_b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter == 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _centroid(bbox: list[float]) -> tuple[float, float]:
    return ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)


@dataclass
class TrackState:
    """Temporary pseudonymous track state within a single mission/video session."""

    track_id: str
    object_class: str
    bbox: list[float]
    first_seen: datetime
    last_seen: datetime
    confidence: float
    positions: list[tuple[datetime, float, float]] = field(default_factory=list)
    missed_frames: int = 0

    @property
    def direction_deg(self) -> float | None:
        if len(self.positions) < 2:
            return None
        _, x0, y0 = self.positions[0]
        _, x1, y1 = self.positions[-1]
        dx, dy = x1 - x0, y1 - y0
        if math.hypot(dx, dy) < 2.0:
            return None
        return (math.degrees(math.atan2(dy, dx)) + 360.0) % 360.0

    def is_stationary(self, movement_threshold_px: float = 12.0) -> bool:
        if len(self.positions) < 2:
            return False
        _, x0, y0 = self.positions[0]
        _, x1, y1 = self.positions[-1]
        return math.hypot(x1 - x0, y1 - y0) <= movement_threshold_px

    @property
    def duration_sec(self) -> float:
        return max(0.0, (self.last_seen - self.first_seen).total_seconds())


class PseudonymousTracker:
    """Assigns temporary pseudonymous track IDs using IoU + centroid proximity."""

    def __init__(
        self,
        iou_threshold: float = 0.2,
        max_centroid_dist_px: float = 90.0,
        max_missed_frames: int = 5,
    ) -> None:
        self.iou_threshold = iou_threshold
        self.max_centroid_dist_px = max_centroid_dist_px
        self.max_missed_frames = max_missed_frames
        self._next_seq = 1
        self.active_tracks: dict[str, TrackState] = {}
        self.completed_tracks: list[TrackState] = []

    def update(self, detections: list[RawDetection], timestamp: datetime) -> list[TrackState]:
        """Match frame detections to active tracks and return updated active tracks."""
        matched_track_ids: set[str] = set()
        updated_tracks: list[TrackState] = []

        for det in detections:
            cx, cy = _centroid(det.bbox)
            best_tid: str | None = None
            best_score = -1.0

            for tid, trk in self.active_tracks.items():
                if tid in matched_track_ids or trk.object_class != det.object_class:
                    continue
                iou = _iou(trk.bbox, det.bbox)
                tcx, tcy = _centroid(trk.bbox)
                dist = math.hypot(cx - tcx, cy - tcy)
                if iou >= self.iou_threshold or dist <= self.max_centroid_dist_px:
                    score = iou + max(0.0, 1.0 - dist / (self.max_centroid_dist_px + 1.0))
                    if score > best_score:
                        best_score = score
                        best_tid = tid

            if best_tid is not None:
                trk = self.active_tracks[best_tid]
                trk.bbox = det.bbox
                trk.last_seen = timestamp
                trk.confidence = (trk.confidence + det.confidence) / 2.0
                trk.positions.append((timestamp, cx, cy))
                trk.missed_frames = 0
                matched_track_ids.add(best_tid)
                updated_tracks.append(trk)
            else:
                tid = f"trk-{self._next_seq:04d}"
                self._next_seq += 1
                trk = TrackState(
                    track_id=tid,
                    object_class=det.object_class,
                    bbox=det.bbox,
                    first_seen=timestamp,
                    last_seen=timestamp,
                    confidence=det.confidence,
                    positions=[(timestamp, cx, cy)],
                )
                self.active_tracks[tid] = trk
                matched_track_ids.add(tid)
                updated_tracks.append(trk)

        # Age out unmatched tracks
        for tid in list(self.active_tracks.keys()):
            if tid not in matched_track_ids:
                self.active_tracks[tid].missed_frames += 1
                if self.active_tracks[tid].missed_frames > self.max_missed_frames:
                    self.completed_tracks.append(self.active_tracks.pop(tid))

        return updated_tracks

    def flush_all(self) -> list[TrackState]:
        """Return all completed and remaining active tracks at end of video/mission."""
        all_tracks = list(self.completed_tracks) + list(self.active_tracks.values())
        self.completed_tracks.clear()
        self.active_tracks.clear()
        return all_tracks
