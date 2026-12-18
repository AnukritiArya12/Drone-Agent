"""Vector store abstraction with pure-Python SQLite search and optional ChromaDB backend."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from abc import ABC, abstractmethod
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

_TOKEN_RE = re.compile(r"[a-z0-9]+")


class VectorDocument(BaseModel):
    """Document stored for semantic/keyword activity and report search."""

    doc_id: str
    property_id: UUID
    zone_id: UUID | None = None
    timestamp_epoch: int
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class BaseVectorStore(ABC):
    """Abstract tenant-isolated vector/semantic store interface."""

    @abstractmethod
    def upsert(self, doc: VectorDocument) -> None:
        """Insert or update a document scoped to property_id."""

    @abstractmethod
    def query(
        self,
        property_id: UUID | str,
        query_text: str,
        n_results: int = 5,
        zone_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        """Search documents strictly filtered by property_id (and optional zone_id)."""


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class SqliteVectorStore(BaseVectorStore):
    """Pure-Python SQLite-backed semantic store (zero external DLL dependencies)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert(self, doc: VectorDocument) -> None:
        meta = {
            **doc.metadata,
            "property_id": str(doc.property_id),
            "timestamp_epoch": int(doc.timestamp_epoch),
        }
        if doc.zone_id is not None:
            meta["zone_id"] = str(doc.zone_id)

        self.conn.execute(
            """
            INSERT INTO vector_documents (
                doc_id, property_id, zone_id, timestamp_epoch, text, metadata
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                property_id = excluded.property_id,
                zone_id = excluded.zone_id,
                timestamp_epoch = excluded.timestamp_epoch,
                text = excluded.text,
                metadata = excluded.metadata
            """,
            (
                doc.doc_id,
                str(doc.property_id),
                str(doc.zone_id) if doc.zone_id else None,
                int(doc.timestamp_epoch),
                doc.text,
                json.dumps(meta),
            ),
        )

    def query(
        self,
        property_id: UUID | str,
        query_text: str,
        n_results: int = 5,
        zone_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM vector_documents WHERE property_id = ?"
        params: list[str] = [str(property_id)]
        if zone_id is not None:
            sql += " AND zone_id = ?"
            params.append(str(zone_id))

        rows = self.conn.execute(sql, tuple(params)).fetchall()
        if not rows:
            return []

        q_tokens = Counter(_TOKEN_RE.findall(query_text.lower()))
        scored: list[dict[str, Any]] = []
        for r in rows:
            d_tokens = Counter(_TOKEN_RE.findall(r["text"].lower()))
            sim = _cosine_similarity(q_tokens, d_tokens)
            scored.append(
                {
                    "id": r["doc_id"],
                    "text": r["text"],
                    "metadata": json.loads(r["metadata"]),
                    "distance": round(1.0 - sim, 6),
                }
            )
        scored.sort(key=lambda item: item["distance"])
        return scored[:n_results]


class VectorStore(BaseVectorStore):
    """ChromaDB-backed vector store (lazy-imported for environments supporting ONNX/tokenizers)."""

    def __init__(
        self,
        persist_dir: Path | str,
        collection_name: str = "activity_narratives",
        embedding_function: Any | None = None,
    ) -> None:
        import chromadb

        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(path=str(self.persist_dir))
        kwargs: dict[str, Any] = {"name": collection_name}
        if embedding_function is not None:
            kwargs["embedding_function"] = embedding_function
        self.collection = self.client.get_or_create_collection(**kwargs)

    def upsert(self, doc: VectorDocument) -> None:
        meta = {
            **doc.metadata,
            "property_id": str(doc.property_id),
            "timestamp_epoch": int(doc.timestamp_epoch),
        }
        if doc.zone_id is not None:
            meta["zone_id"] = str(doc.zone_id)
        self.collection.upsert(ids=[doc.doc_id], documents=[doc.text], metadatas=[meta])

    def query(
        self,
        property_id: UUID | str,
        query_text: str,
        n_results: int = 5,
        zone_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        if zone_id is not None:
            where_filter: dict[str, Any] = {
                "$and": [
                    {"property_id": str(property_id)},
                    {"zone_id": str(zone_id)},
                ]
            }
        else:
            where_filter = {"property_id": str(property_id)}

        count = self.collection.count()
        if count == 0:
            return []

        res = self.collection.query(
            query_texts=[query_text],
            n_results=min(n_results, count),
            where=where_filter,
        )
        ids = res.get("ids", [[]])[0]
        docs = res.get("documents", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        dists = res.get("distances", [[]])[0]
        return [
            {"id": doc_id, "text": text, "metadata": meta, "distance": dist}
            for doc_id, text, meta, dist in zip(ids, docs, metas, dists, strict=False)
        ]
