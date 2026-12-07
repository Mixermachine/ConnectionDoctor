"""SQLite access: connections, pragmas, schema application.

WAL is not optional here. The receive path must never wait on a writer, so reads (the HTTP API and
the console) proceed while the writer thread appends; ``synchronous=NORMAL`` under WAL is the
correct trade for measurement data: a power loss can lose the last transaction, and that second is
then reported as a gap rather than as clean.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 1
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def connect(path: str | Path, *, busy_timeout_ms: int = 10_000) -> sqlite3.Connection:
    """Open a connection with the pragmas this database depends on."""
    if isinstance(path, Path):
        path = str(path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=%d" % busy_timeout_ms)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    return conn


def read_schema() -> str:
    return _SCHEMA_FILE.read_text(encoding="utf-8")


def apply_schema(conn: sqlite3.Connection) -> int:
    """Create the schema at version 1, or verify an existing one. Returns the version."""
    conn.executescript(read_schema())
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    current = (row["v"] or 0) if row else 0
    if current == 0:
        conn.execute(
            "INSERT INTO schema_version (version, applied_at, note) VALUES (?, ?, ?)",
            (SCHEMA_VERSION, time.time(), "initial schema"),
        )
        current = SCHEMA_VERSION
    elif current != SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema v{current} does not match this build's v{SCHEMA_VERSION}; "
            "run a migration rather than deleting measurement data"
        )
    return current


def init_db(path: str | Path, *, busy_timeout_ms: int = 10_000) -> sqlite3.Connection:
    conn = connect(path, busy_timeout_ms=busy_timeout_ms)
    apply_schema(conn)
    return conn
