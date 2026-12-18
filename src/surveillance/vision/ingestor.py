"""Configurable video ingestion and timestamp-synchronized frame sampling."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cv2
import numpy as np


@dataclass
class SampledFrame:
    """In-memory sampled video frame with synchronized timestamp."""

    frame_index: int
    timestamp: datetime
    image: np.ndarray


class VideoIngestor:
    """Reads video files/streams and samples frames at a configurable rate.

    Avoids storing every extracted frame as an independent full-size image;
    only event-linked keyframes are encoded and persisted via MediaStore.
    """

    def __init__(self, sample_fps: float = 1.0) -> None:
        if sample_fps <= 0:
            raise ValueError("sample_fps must be positive.")
        self.sample_fps = sample_fps

    def sample_video(
        self,
        video_path: Path | str,
        start_time: datetime | None = None,
    ) -> Generator[SampledFrame, None, None]:
        """Yield sampled frames from an .mp4 video with synchronized timestamps."""
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise FileNotFoundError(f"Could not open video file: {video_path}")

        base_ts = start_time or datetime.now(UTC)
        try:
            native_fps = cap.get(cv2.CAP_PROP_FPS) or 10.0
            step = max(1, int(round(native_fps / self.sample_fps)))
            idx = 0
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                if idx % step == 0:
                    offset_sec = idx / native_fps
                    yield SampledFrame(
                        frame_index=idx,
                        timestamp=base_ts + timedelta(seconds=offset_sec),
                        image=frame,
                    )
                idx += 1
        finally:
            cap.release()

    @staticmethod
    def encode_keyframe_jpg(frame: np.ndarray, quality: int = 85) -> bytes:
        """Encode an event keyframe to JPEG bytes for MediaStore persistence."""
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            raise RuntimeError("Failed to encode keyframe to JPEG.")
        return buf.tobytes()
