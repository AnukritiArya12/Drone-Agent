"""Synthetic surveillance .mp4 video generator for offline/automated testing."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np


def generate_synthetic_patrol_video(
    output_path: Path | str,
    width: int = 640,
    height: int = 360,
    fps: int = 10,
    duration_sec: int = 6,
) -> Path:
    """Create a synthetic .mp4 video with a stationary car, moving truck, and HUD overlay."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(out), fourcc, float(fps), (width, height))

    total_frames = fps * duration_sec
    try:
        for i in range(total_frames):
            frame = np.zeros((height, width, 3), dtype=np.uint8)
            frame[:] = (25, 25, 25)  # Dark asphalt background

            # 1. Stationary blue car (BGR: 230, 30, 30)
            cv2.rectangle(frame, (100, 180), (170, 225), (230, 30, 30), -1)

            # 2. Moving red truck (BGR: 30, 30, 230) moving left -> right
            truck_x = int(40 + (i / max(1, total_frames - 1)) * 420)
            cv2.rectangle(frame, (truck_x, 90), (truck_x + 90, 145), (30, 30, 230), -1)

            # 3. Neighboring area in top-right (can be masked by PrivacyMasker)
            cv2.rectangle(frame, (500, 10), (620, 70), (30, 230, 30), -1)

            # 4. Simulated HUD telemetry overlay
            cv2.putText(
                frame,
                "ALT: 25.0M BAT: 84% GPS: 28.0050, 77.0050",
                (12, height - 16),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                (240, 240, 240),
                1,
            )
            writer.write(frame)
    finally:
        writer.release()

    return out
