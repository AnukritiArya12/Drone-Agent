"""Privacy masking for unrelated public or neighboring areas before CV & storage."""

from __future__ import annotations

import numpy as np

from surveillance.core.geometry import point_in_polygon


class PrivacyMasker:
    """Applies configured polygon masks to image frames (normalized 0..1 coordinates)."""

    def __init__(self, normalized_polygons: list[list[tuple[float, float]]] | None = None) -> None:
        self.polygons = normalized_polygons or []

    def apply(self, frame: np.ndarray) -> np.ndarray:
        """Return a copy of frame with masked regions blacked out."""
        if not self.polygons:
            return frame.copy()

        masked = frame.copy()
        height, width = masked.shape[:2]

        try:
            import cv2

            for poly in self.polygons:
                pts = np.array(
                    [[int(px * width), int(py * height)] for px, py in poly],
                    dtype=np.int32,
                )
                cv2.fillPoly(masked, [pts], (0, 0, 0))
            return masked
        except ImportError:
            # Pure-NumPy fallback if OpenCV is unavailable
            for poly in self.polygons:
                xs = [int(px * width) for px, _ in poly]
                ys = [int(py * height) for _, py in poly]
                x0, x1 = max(0, min(xs)), min(width, max(xs) + 1)
                y0, y1 = max(0, min(ys)), min(height, max(ys) + 1)
                for y in range(y0, y1):
                    for x in range(x0, x1):
                        if point_in_polygon(x / width, y / height, poly):
                            masked[y, x] = 0
            return masked
