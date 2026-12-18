"""Media storage abstraction and local filesystem implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID


class MediaStore(ABC):
    """Abstract object storage interface for video chunks, keyframes, and clips."""

    @abstractmethod
    def save_bytes(
        self,
        property_id: UUID | str,
        mission_id: UUID | str | None,
        filename: str,
        data: bytes,
        timestamp: datetime | None = None,
    ) -> str:
        """Persist media bytes and return a storage URI."""

    @abstractmethod
    def read_bytes(self, storage_uri: str, property_id: UUID | str) -> bytes:
        """Read media bytes while enforcing property-level isolation."""

    @abstractmethod
    def delete(self, storage_uri: str, property_id: UUID | str) -> bool:
        """Delete a stored media object if it belongs to property_id."""


class LocalMediaStore(MediaStore):
    """Partitioned local filesystem MediaStore (S3/MinIO-compatible key layout)."""

    def __init__(self, root_dir: Path | str) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe_resolve(self, rel_uri: str, property_id: UUID | str) -> Path:
        prop_key = str(property_id)
        if not prop_key or Path(prop_key).name != prop_key or prop_key in {".", ".."}:
            raise PermissionError(f"Invalid property identifier: '{prop_key}'.")
        target = (self.root / rel_uri).resolve()
        prop_prefix = (self.root / prop_key).resolve()
        if not (target.is_relative_to(self.root) and target.is_relative_to(prop_prefix)):
            raise PermissionError(
                f"Access denied: '{rel_uri}' is outside property '{property_id}' scope."
            )
        return target

    def save_bytes(
        self,
        property_id: UUID | str,
        mission_id: UUID | str | None,
        filename: str,
        data: bytes,
        timestamp: datetime | None = None,
    ) -> str:
        ts = timestamp or datetime.now(UTC)
        clean_name = Path(filename).name
        mission_part = str(mission_id) if mission_id else "unassigned"
        rel_path = (
            Path(str(property_id))
            / f"{ts:%Y}"
            / f"{ts:%m}"
            / f"{ts:%d}"
            / mission_part
            / clean_name
        )
        full_path = self._safe_resolve(rel_path.as_posix(), property_id)
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(data)
        return rel_path.as_posix()

    def read_bytes(self, storage_uri: str, property_id: UUID | str) -> bytes:
        target = self._safe_resolve(storage_uri, property_id)
        if not target.exists():
            raise FileNotFoundError(f"Media asset not found: {storage_uri}")
        return target.read_bytes()

    def delete(self, storage_uri: str, property_id: UUID | str) -> bool:
        target = self._safe_resolve(storage_uri, property_id)
        if target.exists():
            target.unlink()
            return True
        return False
