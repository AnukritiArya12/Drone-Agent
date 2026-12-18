"""Unit tests for LocalMediaStore and SqliteVectorStore tenant isolation."""

from pathlib import Path
from uuid import uuid4

import pytest

from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.storage.media_store import LocalMediaStore
from surveillance.storage.vector_store import SqliteVectorStore, VectorDocument


def test_local_media_store_isolation(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    prop_a = uuid4()
    prop_b = uuid4()
    mission_id = uuid4()

    uri = store.save_bytes(prop_a, mission_id, "keyframe_01.jpg", b"fake-jpeg-bytes")
    assert store.read_bytes(uri, prop_a) == b"fake-jpeg-bytes"

    # Cross-property read must be blocked
    with pytest.raises(PermissionError):
        store.read_bytes(uri, prop_b)

    assert store.delete(uri, prop_a) is True
    assert store.delete(uri, prop_a) is False


def test_sqlite_vector_store_tenant_isolation() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    vstore = SqliteVectorStore(conn)
    prop_a = uuid4()
    prop_b = uuid4()
    zone_a = uuid4()

    with db_transaction(conn):
        vstore.upsert(
            VectorDocument(
                doc_id="evt-1",
                property_id=prop_a,
                zone_id=zone_a,
                timestamp_epoch=1700000000,
                text="Red truck stationary near Gate A for 10 minutes",
                metadata={"classification": "UNUSUAL"},
            )
        )
        vstore.upsert(
            VectorDocument(
                doc_id="evt-2",
                property_id=prop_b,
                timestamp_epoch=1700000100,
                text="Person walking near Gate B",
                metadata={"classification": "NORMAL"},
            )
        )

    res_a = vstore.query(property_id=prop_a, query_text="truck at gate", n_results=5)
    assert len(res_a) == 1
    assert res_a[0]["id"] == "evt-1"

    res_b = vstore.query(property_id=prop_b, query_text="truck at gate", n_results=5)
    assert len(res_b) == 1
    assert res_b[0]["id"] == "evt-2"
