"""Typed SQL access. Reads use their own connection; writes go through ``Writer.submit``.

Keeping the two apart is what makes the "receive path never awaits disk" rule checkable: a reader
can hold a connection and a long query without ever stalling the UDP loop, and the writer owns the
only write path.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from src.storage.db import connect


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


@dataclass(slots=True)
class SessionRow:
    session_id: int
    device_label: str
    client_id: int | None
    created_at: float
    state: str
    modes: list[str]
    duration_s: int
    byte_budget: int
    closed_at: float | None
    # The grant a run was admitted under. Recorded so two iterations can be told apart: a result
    # without its grant id cannot be matched to the admission window that produced it (D14).
    grant_id: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SessionRow":
        return cls(
            session_id=row["session_id"],
            device_label=row["device_label"],
            client_id=row["client_id"],
            created_at=row["created_at"],
            state=row["state"],
            modes=json.loads(row["modes"] or "[]"),
            duration_s=row["duration_s"],
            byte_budget=row["byte_budget"],
            closed_at=row["closed_at"],
            grant_id=row["grant_id"] if "grant_id" in row.keys() else None,
        )


# --------------------------------------------------------------------------------------
# Write statements (submitted to the Writer)
# --------------------------------------------------------------------------------------

def q_insert_session(
    *,
    session_id: int,
    client_id: int | None,
    device_label: str,
    modes: Sequence[str],
    duration_s: int,
    byte_budget: int,
    bytes_estimate: int | None,
    remote_addr: str | None,
    client_version: str | None,
    grant_id: str | None,
) -> tuple[str, tuple[Any, ...]]:
    now = time.time()
    return (
        "INSERT INTO sessions (session_id, client_id, device_label, created_at, created_at_iso,"
        " state, modes, duration_s, byte_budget, bytes_estimate, remote_addr, client_version,"
        " grant_id) VALUES (?,?,?,?,?,'active',?,?,?,?,?,?,?)",
        (
            session_id,
            client_id,
            device_label,
            now,
            _iso(now),
            json.dumps(list(modes)),
            duration_s,
            byte_budget,
            bytes_estimate,
            remote_addr,
            client_version,
            grant_id,
        ),
    )


def q_insert_stream(
    *,
    session_id: int,
    stream_id: int,
    mode_name: str,
    rate_hz: float,
    payload_len: int,
    echo_policy: str,
    families: Sequence[str],
    params: dict[str, Any] | None = None,
    is_spare: bool = False,
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT INTO streams (session_id, stream_id, mode_name, rate_hz, payload_len, echo_policy,"
        " families, params, is_spare) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            session_id,
            stream_id,
            mode_name,
            rate_hz,
            payload_len,
            echo_policy,
            json.dumps(list(families)),
            json.dumps(params or {}, sort_keys=True),
            int(is_spare),
        ),
    )


def q_insert_session_key(
    *, session_id: int, salt: bytes, hkdf_info: str
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT OR REPLACE INTO session_keys (session_id, salt, hkdf_info, created_at)"
        " VALUES (?,?,?,?)",
        (session_id, salt, hkdf_info, time.time()),
    )


def q_insert_registration(
    *,
    session_id: int,
    stream_id: int,
    family: str,
    src_ip: str,
    src_port: int,
    first_seq: int | None,
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT OR IGNORE INTO registrations (session_id, stream_id, family, src_ip, src_port,"
        " pinned_at, first_seq) VALUES (?,?,?,?,?,?,?)",
        (session_id, stream_id, family, src_ip, src_port, time.time(), first_seq),
    )


def q_source_change(*, session_id: int, stream_id: int, family: str) -> tuple[str, tuple[Any, ...]]:
    return (
        "UPDATE registrations SET source_change = source_change + 1, last_change_at = ?"
        " WHERE session_id = ? AND stream_id = ? AND family = ?",
        (time.time(), session_id, stream_id, family),
    )


def q_set_session_state(
    *, session_id: int, state: str
) -> tuple[str, tuple[Any, ...]]:
    return (
        "UPDATE sessions SET state = ?, closed_at = COALESCE(?, closed_at) WHERE session_id = ?",
        (state, time.time() if state in ("stopped", "expired", "denied") else None, session_id),
    )


def q_insert_bucket(*, row: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    """Insert or **add to** one 1 s aggregate.

    Additive on purpose. The rings are a 200 ms buffer, so a sample for second T can reach the
    counter after T has already been flushed. With ``INSERT OR REPLACE`` that late sample replaced
    the whole row — 50 received packets became 24, with nothing counted as dropped. Under-counting
    is not a cosmetic error here: it is indistinguishable from loss, and this instrument exists to
    distinguish loss from everything else.
    """
    columns = list(row)
    placeholders = ",".join("?" * len(columns))
    addable = [c for c in ("rx", "ring_dropped") if c in row]
    conflict = (
        "ON CONFLICT(session_id, stream_id, direction, family, bucket_ts) DO UPDATE SET "
        + ", ".join(f"{c} = buckets_1s.{c} + excluded.{c}" for c in addable)
        + (", " if addable else "")
        + "mode_measured = MAX(buckets_1s.mode_measured, excluded.mode_measured)"
    )
    sql = (
        f"INSERT INTO buckets_1s ({','.join(columns)}) VALUES ({placeholders}) {conflict}"
    )
    return sql, tuple(row[c] for c in columns)


def q_insert_gap(*, row: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    columns = list(row) + ["created_at"]
    row = dict(row, created_at=time.time())
    placeholders = ",".join("?" * len(columns))
    sql = f"INSERT INTO gap_events ({','.join(columns)}) VALUES ({placeholders})"
    return sql, tuple(row[c] for c in columns)


def q_insert_instrument_sample(
    *,
    family: str,
    bucket_ts: int,
    rxq_dropped: int,
    ring_dropped: int,
    observations: int,
    rx_clock_source: str,
    rxq_available: bool,
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT OR REPLACE INTO instrument_samples (family, bucket_ts, rxq_dropped, ring_dropped,"
        " observations, rx_clock_source, rxq_available) VALUES (?,?,?,?,?,?,?)",
        (
            family,
            bucket_ts,
            rxq_dropped,
            ring_dropped,
            observations,
            rx_clock_source,
            int(rxq_available),
        ),
    )


def q_insert_audit(
    *,
    actor: str,
    actor_kind: str,
    action: str,
    target: str | None = None,
    detail: dict[str, Any] | str | None = None,
    src_ip: str | None = None,
    user_agent: str | None = None,
    outcome: str = "ok",
) -> tuple[str, tuple[Any, ...]]:
    now = time.time()
    if isinstance(detail, dict):
        detail = json.dumps(detail, sort_keys=True)
    return (
        "INSERT INTO admin_audit (ts, ts_iso, actor, actor_kind, action, target, detail, src_ip,"
        " user_agent, outcome) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (now, _iso(now), actor, actor_kind, action, target, detail, src_ip, user_agent, outcome),
    )


# --------------------------------------------------------------------------------------
# Read side
# --------------------------------------------------------------------------------------

class Repository:
    """Read-only access for the API and for post-session analysis."""

    def __init__(self, db_path: str, *, busy_timeout_ms: int = 10_000) -> None:
        self.db_path = db_path
        self._conn = connect(db_path, busy_timeout_ms=busy_timeout_ms)

    def close(self) -> None:
        self._conn.close()

    # -- sessions --------------------------------------------------------------
    def session(self, session_id: int) -> SessionRow | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return SessionRow.from_row(row) if row else None

    def recent_sessions(self, limit: int = 50) -> list[SessionRow]:
        rows = self._conn.execute(
            "SELECT * FROM sessions ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [SessionRow.from_row(r) for r in rows]

    def session_key(self, session_id: int) -> tuple[bytes, str] | None:
        row = self._conn.execute(
            "SELECT salt, hkdf_info FROM session_keys WHERE session_id = ?", (session_id,)
        ).fetchone()
        return (bytes(row["salt"]), row["hkdf_info"]) if row else None

    def streams(self, session_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM streams WHERE session_id = ? ORDER BY stream_id", (session_id,)
        ).fetchall()

    def registrations(self, session_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM registrations WHERE session_id = ? ORDER BY stream_id, family",
            (session_id,),
        ).fetchall()

    def bucket_rows(self, session_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM buckets_1s WHERE session_id = ? ORDER BY bucket_ts", (session_id,)
        ).fetchall()

    def gaps(self, session_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM gap_events WHERE session_id = ? ORDER BY start_ts", (session_id,)
        ).fetchall()

    def instrument_samples(self, limit: int = 3600) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM instrument_samples ORDER BY bucket_ts DESC LIMIT ?", (limit,)
        ).fetchall()

    def ledger_segments(self, session_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM send_ledger WHERE session_id = ? ORDER BY segment_start_ts",
            (session_id,),
        ).fetchall()

    # -- registry --------------------------------------------------------------
    def client_by_token_hash(self, token_sha256: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM clients WHERE token_sha256 = ? AND status = 'active'",
            (token_sha256,),
        ).fetchone()

    def client(self, client_id: int) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()

    def clients(self) -> list[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM clients ORDER BY created_at").fetchall()

    def active_admin_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM clients WHERE scope = 'admin' AND status = 'active'"
        ).fetchone()
        return int(row["n"]) if row else 0

    def grant_history(self) -> list[sqlite3.Row]:
        """What each grant actually produced. Grouped from sessions, the durable record."""
        return self._conn.execute(
            "SELECT grant_id, COUNT(*) AS sessions, MIN(created_at) AS first_started_at,"
            " MAX(created_at) AS last_started_at"
            " FROM sessions WHERE grant_id IS NOT NULL GROUP BY grant_id"
            " ORDER BY last_started_at DESC"
        ).fetchall()

    def audit_page(self, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM admin_audit ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    # -- accounting ------------------------------------------------------------
    def counts(self) -> dict[str, int]:
        def one(sql: str) -> int:
            row = self._conn.execute(sql).fetchone()
            return int(row[0]) if row else 0

        return {
            "sessions": one("SELECT COUNT(*) FROM sessions"),
            "active_sessions": one("SELECT COUNT(*) FROM sessions WHERE state = 'active'"),
            "clients": one("SELECT COUNT(*) FROM clients WHERE status = 'active'"),
            "gaps": one("SELECT COUNT(*) FROM gap_events"),
            "buckets": one("SELECT COUNT(*) FROM buckets_1s"),
            "audit_rows": one("SELECT COUNT(*) FROM admin_audit"),
        }

    def table_names(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {r["name"] for r in rows}


def execute_many(conn: sqlite3.Connection, items: Iterable[tuple[str, Sequence[Any]]]) -> int:
    """Apply statements in one transaction. Only for startup/tests, never the receive path."""
    count = 0
    conn.execute("BEGIN")
    try:
        for sql, params in items:
            conn.execute(sql, params)
            count += 1
        conn.execute("COMMIT")
    except sqlite3.Error:
        conn.execute("ROLLBACK")
        raise
    return count
