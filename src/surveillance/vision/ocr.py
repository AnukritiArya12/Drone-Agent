"""HUD telemetry overlay OCR extraction (strictly separated from sensor telemetry)."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import numpy as np

_ALT_RE = re.compile(r"ALT[:\s]*(\d+(?:\.\d+)?)\s*M?", re.IGNORECASE)
_BAT_RE = re.compile(r"BAT[:\s]*(\d+(?:\.\d+)?)\s*%?", re.IGNORECASE)
_GPS_RE = re.compile(r"GPS[:\s]*(-?\d+\.\d+)[,\s]+(-?\d+\.\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class OcrTelemetryResult:
    """Extracted visual overlay telemetry with explicit source and confidence."""

    parsed: dict[str, Any]
    raw_text: str
    source: str
    confidence: float


def parse_hud_text(raw_text: str, source: str, confidence: float) -> OcrTelemetryResult:
    """Parse common HUD telemetry fields (ALT, BAT, GPS) from OCR text."""
    parsed: dict[str, Any] = {}
    if m := _ALT_RE.search(raw_text):
        parsed["altitude_m"] = float(m.group(1))
    if m := _BAT_RE.search(raw_text):
        parsed["battery_pct"] = float(m.group(1))
    if m := _GPS_RE.search(raw_text):
        parsed["lat"] = float(m.group(1))
        parsed["lon"] = float(m.group(2))
    return OcrTelemetryResult(
        parsed=parsed,
        raw_text=raw_text,
        source=source,
        confidence=confidence,
    )


class TelemetryOverlayReader(ABC):
    """Abstract interface for reading visible telemetry overlays from video frames."""

    @abstractmethod
    def read_overlay(self, frame: np.ndarray) -> OcrTelemetryResult | None:
        """Extract visible overlay text and parse telemetry fields."""


class RapidOCROverlayReader(TelemetryOverlayReader):
    """Lightweight local ONNX OCR reader via rapidocr-onnxruntime."""

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR

        self._ocr = RapidOCR()

    def read_overlay(self, frame: np.ndarray) -> OcrTelemetryResult | None:
        result, _ = self._ocr(frame)
        if not result:
            return None
        texts = [item[1] for item in result]
        confs = [float(item[2]) for item in result]
        avg_conf = sum(confs) / len(confs) if confs else 0.0
        combined = " ".join(texts)
        return parse_hud_text(combined, source="rapidocr_overlay", confidence=round(avg_conf, 3))
