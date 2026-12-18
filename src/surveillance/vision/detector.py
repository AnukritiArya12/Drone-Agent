"""Object detection interfaces and implementations (YOLO + lightweight motion/blob)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class RawDetection:
    """Single-frame object detection before tracking."""

    object_class: str
    confidence: float
    bbox: list[float]  # [x1, y1, x2, y2] in pixels


class ObjectDetector(ABC):
    """Abstract detector interface (no facial recognition or personal identity inference)."""

    @abstractmethod
    def detect(self, frame: np.ndarray) -> list[RawDetection]:
        """Detect objects in an RGB/BGR frame."""


class YoloObjectDetector(ObjectDetector):
    """Ultralytics YOLOv8n detector (lazy-imported) mapped to surveillance categories."""

    CLASS_MAP = {
        "car": "car",
        "motorcycle": "motorcycle",
        "truck": "truck",
        "bus": "other_vehicle",
        "bicycle": "other_vehicle",
        "person": "person",
        "dog": "animal",
        "cat": "animal",
        "bird": "animal",
        "horse": "animal",
    }

    def __init__(self, model_path: str = "yolov8n.pt", min_confidence: float = 0.35) -> None:
        from ultralytics import YOLO

        self.model = YOLO(model_path)
        self.min_confidence = min_confidence

    def detect(self, frame: np.ndarray) -> list[RawDetection]:
        results = self.model.predict(frame, verbose=False, conf=self.min_confidence)
        detections: list[RawDetection] = []
        for res in results:
            names = res.names
            for box in res.boxes:
                conf = float(box.conf[0])
                cls_name = names[int(box.cls[0])]
                mapped = self.CLASS_MAP.get(cls_name)
                if mapped is None:
                    continue
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
                detections.append(
                    RawDetection(object_class=mapped, confidence=conf, bbox=[x1, y1, x2, y2])
                )
        return detections


class ColorBlobDetector(ObjectDetector):
    """Lightweight deterministic detector for synthetic/test video & CPU-only offline runs.

    Detects distinct foreground objects by color/luminance thresholding against a dark
    background (e.g., synthetic test scenes) without requiring external model weights.
    """

    def __init__(self, min_area: int = 120) -> None:
        self.min_area = min_area

    def detect(self, frame: np.ndarray) -> list[RawDetection]:
        # Frame is BGR (H, W, 3)
        # Classify by dominant channel signature used in synthetic scenes:
        # Blue-dominant -> car, Red-dominant -> truck, Green-dominant -> person
        b = frame[:, :, 0].astype(np.int16)
        g = frame[:, :, 1].astype(np.int16)
        r = frame[:, :, 2].astype(np.int16)

        masks = [
            ("car", (b - r > 60) & (b - g > 60) & (b > 120)),
            ("truck", (r - b > 60) & (r - g > 60) & (r > 120)),
            ("person", (g - r > 60) & (g - b > 60) & (g > 120)),
        ]
        detections: list[RawDetection] = []
        for cls_name, mask in masks:
            ys, xs = np.where(mask)
            if len(xs) < self.min_area:
                continue
            x1, x2 = float(xs.min()), float(xs.max())
            y1, y2 = float(ys.min()), float(ys.max())
            detections.append(
                RawDetection(
                    object_class=cls_name,
                    confidence=0.92,
                    bbox=[x1, y1, x2, y2],
                )
            )
        return detections
