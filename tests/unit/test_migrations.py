"""Schema migrations upgrade existing databases in place and are idempotent."""

from __future__ import annotations

from pathlib import Path

import pytest

from surveillance.db.repositories import DroneRepository
from surveillance.db.session import (
    get_connection,
    get_schema_version,
    init_db,
    list_migrations,
)
from surveillance.storage.media_store import LocalMediaStore


def test_fresh_database_reaches_latest_version_and_reinit_is_noop() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    latest = list_migrations()[-1][0]
    assert get_schema_version(conn) == latest
    init_db(conn)  # running again must not fail or re-apply
    assert get_schema_version(conn) == latest


def test_version_1_database_with_data_is_upgraded(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}"
    conn = get_connection(db_url)
    v1_sql = list_migrations()[0][1].read_text(encoding="utf-8")
    conn.executescript(v1_sql + "\nPRAGMA user_version = 1;")
    prop_id = "00000000-0000-0000-0000-0000000000a1"
    drone_id = "00000000-0000-0000-0000-0000000000d1"
    mission_id = "00000000-0000-0000-0000-0000000000e1"
    ts = "2026-01-01T00:00:00+00:00"
    boundary = '{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}'
    conn.execute(
        "INSERT INTO properties VALUES (?, 'Old', ?, 'UTC', 30, '{}', '{}', ?, ?)",
        (prop_id, boundary, ts, ts),
    )
    conn.execute(
        "INSERT INTO drones VALUES (?, ?, 'D', 'm', 'simulated', '{}', 'idle', 0.5, 0.5, ?)",
        (drone_id, prop_id, ts),
    )
    conn.execute(
        "INSERT INTO patrol_missions (id, property_id, drone_id, waypoints, created_at) "
        'VALUES (?, ?, ?, \'[{"lat": 0.5, "lon": 0.5}]\', ?)',
        (mission_id, prop_id, drone_id, ts),
    )
    conn.commit()

    init_db(conn)
    assert get_schema_version(conn) == list_migrations()[-1][0]
    mission = DroneRepository(conn).get_mission(prop_id, mission_id)
    assert mission is not None
    assert mission.completed_waypoints == 0 and mission.plan_summary == {}
    assert mission.waypoints[0].lat == 0.5


def test_media_store_rejects_path_tricks_in_property_id(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    with pytest.raises(PermissionError):
        store.read_bytes("anything.jpg", "..")
    with pytest.raises(PermissionError):
        store.save_bytes("../outside", None, "x.jpg", b"x")
