"""Unit and integration tests for Phase 3 Video & Visual Intelligence."""

from datetime import UTC, datetime
from pathlib import Path

from surveillance.db.repositories import EventRepository, PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.schemas import ActivityType, GeoPolygon, MonitoringZone, Property, ZoneType
from surveillance.storage.media_store import LocalMediaStore
from surveillance.vision.detector import ColorBlobDetector
from surveillance.vision.ocr import parse_hud_text
from surveillance.vision.pipeline import VisualIntelligencePipeline
from surveillance.vision.privacy import PrivacyMasker
from surveillance.vision.synthetic import generate_synthetic_patrol_video


def _sample_poly() -> GeoPolygon:
    return GeoPolygon(
        coordinates=[[[77.0, 28.0], [77.01, 28.0], [77.01, 28.01], [77.0, 28.01], [77.0, 28.0]]]
    )


def test_hud_ocr_parser_separates_source_and_confidence() -> None:
    res = parse_hud_text(
        "ALT: 25.0M BAT: 84% GPS: 28.0050, 77.0050",
        source="rapidocr_overlay",
        confidence=0.91,
    )
    assert res.source == "rapidocr_overlay"
    assert res.confidence == 0.91
    assert res.parsed["altitude_m"] == 25.0
    assert res.parsed["battery_pct"] == 84.0
    assert res.parsed["lat"] == 28.0050
    assert res.parsed["lon"] == 77.0050


def test_visual_pipeline_on_synthetic_video(tmp_path: Path) -> None:
    video_path = generate_synthetic_patrol_video(tmp_path / "patrol.mp4", fps=10, duration_sec=6)
    conn = init_db(get_connection("sqlite:///:memory:"))
    media_store = LocalMediaStore(tmp_path / "media")

    # Mask top-right neighboring area (normalized coordinates covering x=[0.75..1.0], y=[0.0..0.25])
    masker = PrivacyMasker(
        normalized_polygons=[[(0.75, 0.0), (1.0, 0.0), (1.0, 0.25), (0.75, 0.25)]]
    )
    pipeline = VisualIntelligencePipeline(
        conn=conn,
        media_store=media_store,
        detector=ColorBlobDetector(),
        privacy_masker=masker,
        sample_fps=1.0,
        stationary_loiter_sec=10.0,
    )

    with db_transaction(conn):
        prop_repo = PropertyRepository(conn)
        prop = prop_repo.create_property(Property(name="West Yard", boundary=_sample_poly()))
        zone = prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Main Yard",
                zone_type=ZoneType.GENERAL,
                polygon=_sample_poly(),
            )
        )

        result = pipeline.process_video(
            video_path=video_path,
            property_id=prop.id,
            zone_id=zone.id,
            start_time=datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC),
        )

        # 6 seconds at 1 FPS => 6 sampled keyframes (not 60 raw frames)
        assert len(result["media_assets"]) == 6
        events = EventRepository(conn).query_activity_events(prop.id)
        by_class = {e.object_class: e for e in events}

        # PrivacyMasker blacked out the neighboring green box, so no "person" was detected
        assert "person" not in by_class
        assert "car" in by_class
        assert "truck" in by_class

        assert by_class["car"].activity_type == ActivityType.STATIONARY
        assert by_class["truck"].activity_type == ActivityType.TRANSIT
        assert by_class["truck"].direction_deg is not None
        assert len(by_class["car"].evidence_media_ids) == 1
