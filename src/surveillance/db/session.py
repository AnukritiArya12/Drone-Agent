"""SQLite connection management and versioned schema migrations.

Migrations live in ``db/migrations/NNNN_description.sql`` and are applied in order.
The applied version is tracked with SQLite's built-in ``PRAGMA user_version``, so an
existing database is upgraded in place and a new database is built from scratch.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from surveillance.config import get_settings

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_RE = re.compile(r"^(\d{4})_[\w-]+\.sql$")


def _sqlite_path_from_url(database_url: str) -> str:
    if database_url.startswith("sqlite:///"):
        return database_url.removeprefix("sqlite:///")
    return database_url


def get_connection(database_url: str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with row_factory=sqlite3.Row and foreign keys ON.

    The connection may be handed to worker threads (e.g. LangGraph tool execution);
    callers sharing one connection across threads must serialize access themselves.
    """
    url = database_url or get_settings().database_url
    db_path = _sqlite_path_from_url(url)
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if db_path != ":memory:":
        # WAL lets the API keep reading while mission/escalation workers write.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def list_migrations() -> list[tuple[int, Path]]:
    """Return (version, path) for every migration file, sorted by version."""
    found: list[tuple[int, Path]] = []
    for path in MIGRATIONS_DIR.glob("*.sql"):
        match = _MIGRATION_RE.match(path.name)
        if match:
            found.append((int(match.group(1)), path))
    found.sort()
    versions = [v for v, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"Migration versions must be contiguous from 0001: {versions}")
    return found


def get_schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """Apply all pending migrations and return the connection."""
    connection = conn or get_connection()
    current = get_schema_version(connection)
    for version, path in list_migrations():
        if version <= current:
            continue
        logger.info("Applying database migration %s", path.name)
        script = path.read_text(encoding="utf-8")
        # executescript commits implicitly, so each migration and its version bump are
        # wrapped in one explicit transaction to keep them atomic.
        connection.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    return connection


@contextmanager
def db_transaction(conn: sqlite3.Connection) -> Generator[sqlite3.Connection, None, None]:
    """Commit on success, roll back on any exception."""
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
