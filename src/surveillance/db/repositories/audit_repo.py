"""Audit log and user account repositories using simple SQLite SQL."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from uuid import UUID, uuid4

from surveillance.core.audit import AuditRecord
from surveillance.core.security import Role, hash_password
from surveillance.core.timeutil import utc_iso
from surveillance.schemas.alerts import UserAccount


class AuditRepository:
    """Append-only audit trail repository."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def log(self, record: AuditRecord) -> AuditRecord:
        self.conn.execute(
            """
            INSERT INTO audit_logs (
                id, actor_id, action, resource_type, resource_id,
                property_id, details, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(record.id),
                record.actor_id,
                record.action,
                record.resource_type,
                record.resource_id,
                record.property_id,
                json.dumps(record.details),
                utc_iso(record.timestamp),
            ),
        )
        return record

    def list_for_property(self, property_id: UUID | str, limit: int = 100) -> list[AuditRecord]:
        rows = self.conn.execute(
            """
            SELECT * FROM audit_logs
            WHERE property_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (str(property_id), limit),
        ).fetchall()
        return [
            AuditRecord(
                id=UUID(r["id"]),
                actor_id=r["actor_id"],
                action=r["action"],
                resource_type=r["resource_type"],
                resource_id=r["resource_id"],
                property_id=r["property_id"],
                details=json.loads(r["details"]),
                timestamp=datetime.fromisoformat(r["timestamp"]),
            )
            for r in rows
        ]


class UserRepository:
    """User account management for RBAC."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def create_user(
        self,
        username: str,
        password: str,
        role: Role = Role.VIEWER,
        property_ids: list[UUID] | None = None,
    ) -> UserAccount:
        user_id = uuid4()
        created_at = datetime.now(UTC)
        prop_strs = [str(p) for p in (property_ids or [])]
        self.conn.execute(
            """
            INSERT INTO users (
                id, username, password_hash, role, property_ids, is_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (
                str(user_id),
                username,
                hash_password(password),
                role.value,
                json.dumps(prop_strs),
                utc_iso(created_at),
            ),
        )
        return UserAccount(
            id=user_id,
            username=username,
            role=role,
            property_ids=property_ids or [],
            is_active=True,
            created_at=created_at,
        )

    @staticmethod
    def _to_account(row: sqlite3.Row) -> UserAccount:
        return UserAccount(
            id=UUID(row["id"]),
            username=row["username"],
            role=Role(row["role"]),
            property_ids=[UUID(p) for p in json.loads(row["property_ids"])],
            is_active=bool(row["is_active"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def get_by_username(self, username: str) -> tuple[UserAccount, str] | None:
        """Return the account and its password hash (for login only)."""
        row = self.conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            return None
        return self._to_account(row), row["password_hash"]

    def get_by_id(self, user_id: UUID | str) -> UserAccount | None:
        row = self.conn.execute("SELECT * FROM users WHERE id = ?", (str(user_id),)).fetchone()
        return self._to_account(row) if row else None

    def list_users_with_access(self, property_id: UUID | str) -> list[UserAccount]:
        """Active users who may see a property: admins plus users scoped to it."""
        rows = self.conn.execute("SELECT * FROM users WHERE is_active = 1 ORDER BY username")
        pid = UUID(str(property_id))
        return [
            account
            for account in (self._to_account(r) for r in rows.fetchall())
            if account.role == Role.ADMIN or pid in account.property_ids
        ]
