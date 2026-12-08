"""Retention: age and size, with a preview that mutates nothing.

Two things this module refuses to do, both because the obvious implementation is wrong:

1. **Trust `ON DELETE CASCADE`.** `streams`, `registrations` and `session_keys` cascade, but
   `buckets_1s`, `gap_events` and `send_ledger` have **no foreign key to `sessions` at all**. Deleting
   a session therefore leaves its buckets behind — the largest tables in the database. A prune built on
   `DELETE FROM sessions` would report success while the database kept growing, and the size cap would
   never be met. Children are deleted explicitly, in one transaction.

2. **Estimate freed bytes.** "This session is about 40 MB" is an invented number, and the size cap is
   enforced against real page accounting: `(page_count - freelist_count) * page_size`, re-measured
   after each deletion. The loop stops when the live size is under the cap, and says how many sessions
   it deleted to get there.

An active session is never a candidate, whatever its age: a capture in progress is the only thing this
instrument exists to produce.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Any

# Deleted before the session row, because none of these declare a foreign key.
CHILD_TABLES: tuple[tuple[str, str], ...] = (
    ("buckets_1s", "session_id"),
    ("gap_events", "session_id"),
    ("send_ledger", "session_id"),
)

# Not session-scoped: the instrument's own per-family drop samples.
GLOBAL_TABLES: tuple[tuple[str, str], ...] = (
    ("instrument_samples", "bucket_ts"),
)

DAY_S = 86_400.0


@dataclass(frozen=True)
class Policy:
    retention_days: float = 7.0
    retention_bytes: int = 5 * 1024**3

    @property
    def cutoff_s(self) -> float:
        return self.retention_days * DAY_S


def live_bytes(conn: sqlite3.Connection) -> int:
    """Bytes actually held by data, not by the file.

    A deleted row moves its page to the freelist; the file does not shrink without `VACUUM`. Measuring
    the file would make the size cap unreachable by construction, so this measures live pages.
    """
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return max(0, page_count - freelist) * page_size


def _age_candidates(
    conn: sqlite3.Connection, policy: Policy, now: float
) -> list[dict[str, Any]]:
    """Finished sessions past the age limit. Active ones are excluded, always."""
    cutoff = now - policy.cutoff_s
    rows = conn.execute(
        "SELECT session_id, state, created_at, closed_at, device_label"
        " FROM sessions"
        " WHERE state != 'active'"
        "   AND COALESCE(closed_at, created_at) < ?"
        " ORDER BY COALESCE(closed_at, created_at)",
        (cutoff,),
    ).fetchall()
    return [
        {
            "session_id": int(row["session_id"]),
            "state": row["state"],
            "device_label": row["device_label"],
            "ended_at": row["closed_at"] or row["created_at"],
        }
        for row in rows
    ]


def _oldest_finished(
    conn: sqlite3.Connection, exclude: set[int], limit: int = 1
) -> list[int]:
    rows = conn.execute(
        "SELECT session_id FROM sessions WHERE state != 'active'"
        " ORDER BY COALESCE(closed_at, created_at) LIMIT ?",
        (limit + len(exclude),),
    ).fetchall()
    out = []
    for row in rows:
        session_id = int(row["session_id"])
        if session_id in exclude:
            continue
        out.append(session_id)
        if len(out) >= limit:
            break
    return out


def preview(
    conn: sqlite3.Connection, policy: Policy, *, now: float | None = None
) -> dict[str, Any]:
    """What a prune would do. Reads only: no DELETE, no UPDATE, no VACUUM."""
    moment = now if now is not None else time.time()
    age = _age_candidates(conn, policy, moment)
    size = live_bytes(conn)
    counts = {}
    ids = [item["session_id"] for item in age]
    if ids:
        placeholders = ",".join("?" * len(ids))
        for table, column in CHILD_TABLES:
            counts[table] = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})",
                    tuple(ids),
                ).fetchone()[0]
            )
    else:
        counts = {table: 0 for table, _ in CHILD_TABLES}
    return {
        "now": round(moment, 3),
        "policy": {
            "retention_days": policy.retention_days,
            "retention_bytes": policy.retention_bytes,
        },
        "age": {
            "cutoff_s": round(moment - policy.cutoff_s, 3),
            "sessions": len(age),
            "candidates": age[:200],
            "truncated": len(age) > 200,
            "child_rows": counts,
        },
        "size": {
            "live_bytes": size,
            "cap_bytes": policy.retention_bytes,
            "over_by_bytes": max(0, size - policy.retention_bytes),
            # Stated rather than estimated: the exact set depends on how many pages each deletion
            # frees, and a fabricated per-session byte figure would be the same mistake as a
            # fabricated gap count.
            "would_delete_oldest_until_under_cap": size > policy.retention_bytes,
        },
        "never_touched": ["sessions in state 'active'", "the audit trail"],
        "mutates_nothing": True,
    }


def apply(
    conn: sqlite3.Connection, policy: Policy, *, now: float | None = None
) -> dict[str, Any]:
    """Delete what the policy says, then enforce the size cap by re-measuring."""
    moment = now if now is not None else time.time()
    deleted: list[int] = []
    child_rows = {table: 0 for table, _ in CHILD_TABLES}

    def remove(session_ids: list[int]) -> None:
        if not session_ids:
            return
        placeholders = ",".join("?" * len(session_ids))
        conn.execute("BEGIN")
        try:
            for table, column in CHILD_TABLES:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE {column} IN ({placeholders})", tuple(session_ids)
                )
                child_rows[table] += max(0, cursor.rowcount)
            conn.execute(
                f"DELETE FROM sessions WHERE session_id IN ({placeholders})", tuple(session_ids)
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        deleted.extend(session_ids)

    age = [item["session_id"] for item in _age_candidates(conn, policy, moment)]
    remove(age)

    # Global instrument samples are not session-scoped; prune them by age.
    for table, column in GLOBAL_TABLES:
        cutoff_ts = int(moment - policy.cutoff_s)
        conn.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff_ts,))

    size = live_bytes(conn)
    size_deleted: list[int] = []
    while size > policy.retention_bytes:
        oldest = _oldest_finished(conn, set(deleted))
        if not oldest:
            break
        remove(oldest)
        size_deleted.extend(oldest)
        size = live_bytes(conn)

    return {
        "deleted_sessions": len(deleted),
        "deleted_by_age": len(age),
        "deleted_by_size": len(size_deleted),
        "deleted_ids": deleted,
        "child_rows": child_rows,
        "live_bytes_after": size,
        "cap_bytes": policy.retention_bytes,
        "under_cap": size <= policy.retention_bytes,
    }
