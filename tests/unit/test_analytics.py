"""Unit tests for Phase 4 Historical Baselines and 5-Class Anomaly Detection."""

from datetime import UTC, datetime, timedelta

from surveillance.analytics import AnomalyClassifier, BaselineEngine, ClassificationPolicy
from surveillance.db.repositories import EventRepository, PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.schemas import (
    ActivityEvent,
    ActivityType,
    ClassificationLabel,
    GeoPolygon,
    MonitoringZone,
    Property,
    ZoneType,
)
from surveillance.storage.vector_store import SqliteVectorStore


def _poly() -> GeoPolygon:
    return GeoPolygon(
        coordinates=[[[77.0, 28.0], [77.01, 28.0], [77.01, 28.01], [77.0, 28.01], [77.0, 28.0]]]
    )


def test_baselines_and_five_class_anomaly_rules() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    vstore = SqliteVectorStore(conn)
    classifier = AnomalyClassifier(
        conn, vector_store=vstore, policy=ClassificationPolicy(min_confidence=0.45)
    )
    baseline_engine = BaselineEngine(conn)

    with db_transaction(conn):
        prop_repo = PropertyRepository(conn)
        event_repo = EventRepository(conn)

        prop = prop_repo.create_property(Property(name="Logistics Hub", boundary=_poly()))
        parking = prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Parking Lot",
                zone_type=ZoneType.PARKING,
                polygon=_poly(),
                rules_config={"quiet_hours": [22, 5], "max_dwell_sec": 600},
            )
        )
        restricted = prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Server Vault Perimeter",
                zone_type=ZoneType.RESTRICTED,
                polygon=_poly(),
                rules_config={"quiet_hours": [22, 5], "forbidden_classes": ["person", "car"]},
            )
        )

        # Seed 4 normal daytime parking events at 10:00 AM (~60s dwell)
        base_day = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
        for d in range(4):
            ts = base_day + timedelta(days=d)
            event_repo.add_activity_event(
                ActivityEvent(
                    property_id=prop.id,
                    zone_id=parking.id,
                    track_id=f"hist-{d}",
                    object_class="car",
                    activity_type=ActivityType.STATIONARY,
                    start_time=ts,
                    end_time=ts + timedelta(seconds=60 + d * 2),
                    duration_sec=float(60 + d * 2),
                    confidence=0.90,
                )
            )

        baselines = baseline_engine.rebuild_baselines(
            prop.id, window_type="weekly", reference_time=base_day + timedelta(days=5)
        )
        assert len(baselines) == 1
        assert baselines[0].sample_size == 4

        # 1. Low confidence -> UNKNOWN (never SUSPICIOUS/DANGEROUS)
        evt_unknown = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=restricted.id,
                track_id="trk-u1",
                object_class="person",
                activity_type=ActivityType.TRANSIT,
                start_time=datetime(2026, 12, 15, 23, 0, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 23, 0, 10, tzinfo=UTC),
                duration_sec=10.0,
                confidence=0.30,
            )
        )
        c_unknown = classifier.classify_event(evt_unknown)
        assert c_unknown.classification == ClassificationLabel.UNKNOWN

        # 2. Normal daytime car in parking -> NORMAL
        evt_normal = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=parking.id,
                track_id="trk-n1",
                object_class="car",
                activity_type=ActivityType.STATIONARY,
                start_time=datetime(2026, 12, 15, 10, 15, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 10, 16, 0, tzinfo=UTC),
                duration_sec=60.0,
                confidence=0.91,
            )
        )
        c_normal = classifier.classify_event(evt_normal)
        assert c_normal.classification == ClassificationLabel.NORMAL

        # 3. Single quiet-hours observation in parking -> UNUSUAL
        evt_unusual = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=parking.id,
                track_id="trk-un1",
                object_class="car",
                activity_type=ActivityType.TRANSIT,
                start_time=datetime(2026, 12, 15, 23, 15, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 23, 15, 20, tzinfo=UTC),
                duration_sec=20.0,
                confidence=0.88,
            )
        )
        c_unusual = classifier.classify_event(evt_un1 := evt_unusual)
        assert c_unusual.classification == ClassificationLabel.UNUSUAL
        assert evt_un1.id == c_unusual.activity_event_id

        # 4a. Restricted zone daytime transit is a single indicator -> UNUSUAL only
        evt_single = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=restricted.id,
                track_id="trk-r1",
                object_class="truck",
                activity_type=ActivityType.TRANSIT,
                start_time=datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 14, 0, 15, tzinfo=UTC),
                duration_sec=15.0,
                confidence=0.89,
            )
        )
        assert classifier.classify_event(evt_single).classification == ClassificationLabel.UNUSUAL

        # 4b. Restricted zone + forbidden class describe the same location fact: not
        #     double-counted, so still UNUSUAL (never DANGEROUS from one fact).
        evt_same_fact = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=restricted.id,
                track_id="trk-r2",
                object_class="person",
                activity_type=ActivityType.TRANSIT,
                start_time=datetime(2026, 12, 15, 14, 5, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 14, 5, 15, tzinfo=UTC),
                duration_sec=15.0,
                confidence=0.95,
            )
        )
        c_same = classifier.classify_event(evt_same_fact)
        assert c_same.classification == ClassificationLabel.UNUSUAL
        assert c_same.supporting_factors["independent_categories"] == ["location"]

        # 4c. Restricted zone + quiet hours are independent indicators -> SUSPICIOUS
        evt_susp = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=restricted.id,
                track_id="trk-s1",
                object_class="truck",
                activity_type=ActivityType.TRANSIT,
                start_time=datetime(2026, 12, 15, 23, 10, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 23, 10, 15, tzinfo=UTC),
                duration_sec=15.0,
                confidence=0.89,
            )
        )
        c_susp = classifier.classify_event(evt_susp)
        assert c_susp.classification == ClassificationLabel.SUSPICIOUS

        # 5. Restricted zone + forbidden class + quiet hours + loitering -> DANGEROUS
        evt_danger = event_repo.add_activity_event(
            ActivityEvent(
                property_id=prop.id,
                zone_id=restricted.id,
                track_id="trk-d1",
                object_class="person",
                activity_type=ActivityType.LOITERING,
                start_time=datetime(2026, 12, 15, 23, 30, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, 23, 35, 0, tzinfo=UTC),
                duration_sec=300.0,
                confidence=0.92,
            )
        )
        c_danger = classifier.classify_event(evt_danger)
        assert c_danger.classification == ClassificationLabel.DANGEROUS

        # Human verification & semantic search check
        classifier.verify_classification(c_susp.id, verified_by="reviewer_1")
        hits = vstore.query(prop.id, "loitering person server vault")
        assert len(hits) >= 1


def test_quiet_hours_and_baselines_use_property_timezone() -> None:
    """Quiet hours are configured in local time: 17:30 UTC is 23:00 in Asia/Kolkata."""
    conn = init_db(get_connection("sqlite:///:memory:"))
    classifier = AnomalyClassifier(conn)
    with db_transaction(conn):
        prop_repo = PropertyRepository(conn)
        event_repo = EventRepository(conn)
        prop = prop_repo.create_property(
            Property(name="Pune Yard", boundary=_poly(), timezone="Asia/Kolkata")
        )
        zone = prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="Yard",
                zone_type=ZoneType.GENERAL,
                polygon=_poly(),
                rules_config={"quiet_hours": [22, 5]},
            )
        )

        def _event(hour: int, minute: int) -> ActivityEvent:
            start = datetime(2026, 12, 15, hour, minute, tzinfo=UTC)
            return event_repo.add_activity_event(
                ActivityEvent(
                    property_id=prop.id,
                    zone_id=zone.id,
                    track_id=f"trk-{hour}{minute}",
                    object_class="car",
                    activity_type=ActivityType.TRANSIT,
                    start_time=start,
                    end_time=start + timedelta(seconds=20),
                    duration_sec=20.0,
                    confidence=0.9,
                )
            )

        late_local = classifier.classify_event(_event(17, 30))  # 23:00 IST
        assert late_local.classification == ClassificationLabel.UNUSUAL
        assert "local" in late_local.explanation

        early_local = classifier.classify_event(_event(23, 0))  # 04:30 IST next day: quiet
        assert early_local.classification == ClassificationLabel.UNUSUAL

        daytime = classifier.classify_event(_event(6, 0))  # 11:30 IST
        assert daytime.classification == ClassificationLabel.NORMAL

        baselines = BaselineEngine(conn).rebuild_baselines(
            prop.id, window_type="weekly", reference_time=datetime(2026, 12, 16, tzinfo=UTC)
        )
        assert sorted(b.hour_of_day for b in baselines) == [4, 11, 23]
        # 1 event in a 7-day window: days without events count as zero.
        assert all(abs(b.mean_count - 1 / 7) < 1e-3 for b in baselines)
