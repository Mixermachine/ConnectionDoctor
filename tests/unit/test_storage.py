"""Phase 1 gate: the schema is settled, the audit table is append-only, the writer never blocks."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from src.storage.db import SCHEMA_VERSION, apply_schema, connect, init_db
from src.storage.repository import (
    Repository,
    execute_many,
    q_insert_audit,
    q_insert_bucket,
    q_insert_gap,
    q_insert_registration,
    q_insert_session,
    q_insert_session_key,
    q_insert_stream,
)
from src.storage.writer import Writer

EXPECTED_TABLES = {
    "sessions",
    "streams",
    "registrations",
    "session_keys",
    "buckets_1s",
    "gap_events",
    "send_ledger",
    "control_samples",
    "wifi_samples",
    "notes",
    "clients",
    "admin_audit",
    "raw_files",
    "schema_version",
}


@pytest.fixture()
def db_path(tmp_path) -> str:
    path = str(tmp_path / "cd.sqlite3")
    init_db(path).close()
    return path


def test_every_table_the_plan_names_exists(db_path: str) -> None:
    repo = Repository(db_path)
    try:
        assert EXPECTED_TABLES <= repo.table_names()
    finally:
        repo.close()


def test_schema_version_is_recorded_once(db_path: str) -> None:
    conn = connect(db_path)
    try:
        assert apply_schema(conn) == SCHEMA_VERSION
        rows = conn.execute("SELECT version FROM schema_version").fetchall()
        assert [r["version"] for r in rows] == [SCHEMA_VERSION]
    finally:
        conn.close()


def test_a_future_schema_is_refused_rather_than_overwritten(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                     (SCHEMA_VERSION + 5, time.time()))
        with pytest.raises(RuntimeError, match="does not match"):
            apply_schema(conn)
    finally:
        conn.close()


def test_admin_audit_is_append_only(db_path: str) -> None:
    conn = connect(db_path)
    try:
        execute_many(conn, [q_insert_audit(actor="op", actor_kind="admin", action="arm")])
        for sql in ("UPDATE admin_audit SET action = 'tampered'", "DELETE FROM admin_audit"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)
    finally:
        conn.close()


def test_wal_is_enabled(db_path: str) -> None:
    conn = connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_foreign_key_deleting_a_session_removes_its_streams(db_path: str) -> None:
    conn = connect(db_path)
    try:
        execute_many(
            conn,
            [
                q_insert_session(
                    session_id=7, client_id=None, device_label="d", modes=["audio"],
                    duration_s=60, byte_budget=1, bytes_estimate=1, remote_addr=None,
                    client_version=None, grant_id=None,
                ),
                q_insert_stream(
                    session_id=7, stream_id=1, mode_name="audio", rate_hz=50, payload_len=160,
                    echo_policy="all", families=["v4"],
                ),
                q_insert_session_key(session_id=7, salt=b"0" * 16, hkdf_info="7"),
            ],
        )
        conn.execute("DELETE FROM sessions WHERE session_id = 7")
        assert conn.execute("SELECT COUNT(*) FROM streams").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM session_keys").fetchone()[0] == 0
    finally:
        conn.close()


def test_registration_pin_is_written_once_and_changes_are_counted(db_path: str) -> None:
    conn = connect(db_path)
    try:
        execute_many(
            conn,
            [
                q_insert_session(
                    session_id=9, client_id=None, device_label="d", modes=["audio"],
                    duration_s=60, byte_budget=1, bytes_estimate=1, remote_addr=None,
                    client_version=None, grant_id=None,
                ),
                q_insert_registration(
                    session_id=9, stream_id=1, family="v4", src_ip="203.0.113.9", src_port=4444,
                    first_seq=10,
                ),
            ],
        )
        # INSERT OR IGNORE: a second pin attempt must not overwrite the original tuple.
        execute_many(
            conn,
            [
                q_insert_registration(
                    session_id=9, stream_id=1, family="v4", src_ip="198.51.100.7", src_port=5555,
                    first_seq=11,
                )
            ],
        )
        row = conn.execute("SELECT * FROM registrations WHERE session_id = 9").fetchone()
        assert row["src_ip"] == "203.0.113.9"
        assert row["source_change"] == 0
    finally:
        conn.close()


def test_bucket_round_trip_keeps_absent_metrics_absent(db_path: str) -> None:
    """A NULL is the difference between 'not measured' and 'measured, and clean'."""
    conn = connect(db_path)
    try:
        execute_many(
            conn,
            [
                q_insert_session(
                    session_id=11, client_id=None, device_label="d", modes=["audio"],
                    duration_s=60, byte_budget=1, bytes_estimate=1, remote_addr=None,
                    client_version=None, grant_id=None,
                ),
                q_insert_bucket(
                    row={
                        "session_id": 11, "stream_id": 1, "direction": "up", "family": "v4",
                        "bucket_ts": 1_700_000_000, "rx": 50, "expected": 50,
                    }
                ),
            ],
        )
        row = conn.execute("SELECT * FROM buckets_1s").fetchone()
        assert row["rx"] == 50
        assert row["loss_pct"] is None
        assert row["reorder_unobserved"] == 0
        assert row["echo_throttled"] == 0
    finally:
        conn.close()


def test_gap_event_requires_axis_a(db_path: str) -> None:
    conn = connect(db_path)
    try:
        execute_many(
            conn,
            [
                q_insert_session(
                    session_id=12, client_id=None, device_label="d", modes=["audio"],
                    duration_s=60, byte_budget=1, bytes_estimate=1, remote_addr=None,
                    client_version=None, grant_id=None,
                ),
            ],
        )
        with pytest.raises(sqlite3.IntegrityError):
            execute_many(
                conn,
                [
                    q_insert_gap(
                        row={
                            "session_id": 12, "stream_id": 1, "direction": "up", "family": "v4",
                            "mode_name": "audio", "start_ts": time.time(), "axis_b": None,
                        }
                    )
                ],
            )
    finally:
        conn.close()


# -- writer ---------------------------------------------------------------------------

def test_writer_persists_submitted_rows(db_path: str) -> None:
    w = Writer(db_path, flush_interval_ms=20)
    w.start()
    try:
        w.submit(
            *q_insert_session(
                session_id=21, client_id=None, device_label="w", modes=["audio"], duration_s=5,
                byte_budget=1, bytes_estimate=1, remote_addr=None, client_version=None,
                grant_id=None,
            )
        )
        assert w.flush(timeout=5.0)
    finally:
        w.stop()
    assert w.written == 1
    assert w.errors == 0
    repo = Repository(db_path)
    try:
        assert repo.session(21) is not None
    finally:
        repo.close()


def test_writer_never_blocks_and_counts_what_it_drops(db_path: str) -> None:
    """A full queue must degrade visibly (a counter), never stall the receive path."""
    drops: list[int] = []
    w = Writer(db_path, queue_max=4, flush_interval_ms=50, on_drop=drops.append)
    # No thread started: nothing drains, so the queue fills after 4 items.
    accepted = [w.submit("SELECT 1") for _ in range(10)]
    assert accepted.count(True) == 4
    assert accepted.count(False) == 6
    assert w.dropped == 6
    assert drops, "on_drop must be notified so the integrity gate can see it"


def test_writer_reports_a_bad_statement_instead_of_dying(db_path: str) -> None:
    w = Writer(db_path, flush_interval_ms=20)
    w.start()
    try:
        w.submit("INSERT INTO nope (x) VALUES (1)")
        w.submit(
            *q_insert_session(
                session_id=22, client_id=None, device_label="w", modes=["audio"], duration_s=5,
                byte_budget=1, bytes_estimate=1, remote_addr=None, client_version=None,
                grant_id=None,
            )
        )
        assert w.flush(timeout=5.0)
        time.sleep(0.05)
    finally:
        w.stop()
    assert w.errors >= 1
    assert w.last_error
    # The measurement batched alongside the malformed row must still be stored: losing a good
    # bucket because a neighbour was malformed would silently create a hole in the record.
    repo = Repository(db_path)
    try:
        assert repo.session(22) is not None
    finally:
        repo.close()


def test_a_late_sample_adds_to_a_bucket_instead_of_replacing_it(db_path: str) -> None:
    """The concrete bug: 50 received packets became 40 because a late sample replaced the row.

    Under-counting received packets is indistinguishable from loss, and this instrument's whole
    purpose is to distinguish loss from everything else.
    """
    conn = connect(db_path)
    try:
        execute_many(
            conn,
            [
                q_insert_session(
                    session_id=31, client_id=None, device_label="d", modes=["audio"],
                    duration_s=60, byte_budget=1, bytes_estimate=1, remote_addr=None,
                    client_version=None, grant_id=None,
                ),
                q_insert_bucket(
                    row={"session_id": 31, "stream_id": 1, "direction": "up", "family": "v4",
                         "bucket_ts": 100, "rx": 40, "expected": 0, "ring_dropped": 0}
                ),
                q_insert_bucket(
                    row={"session_id": 31, "stream_id": 1, "direction": "up", "family": "v4",
                         "bucket_ts": 100, "rx": 10, "expected": 0, "ring_dropped": 0}
                ),
            ],
        )
        row = conn.execute("SELECT rx FROM buckets_1s WHERE bucket_ts = 100").fetchone()
        assert row["rx"] == 50, "a late sample arrived and was added, not substituted"
    finally:
        conn.close()


def test_flush_waits_for_the_commit_not_the_dequeue(db_path: str, monkeypatch) -> None:
    """The old flush tested `queue.empty()`, but the worker dequeues before it writes. So flush could
    return True while the last rows were still in flight -- which is how a CI run reported a missing
    session row that passed three times locally.

    The write is slowed down deliberately: by the time the item has left the queue, the commit is still
    400 ms away. A flush that watched the queue would return at once; one that waits for the commit
    does not.
    """
    w = Writer(db_path, flush_interval_ms=1)
    writing = threading.Event()
    original_apply = Writer._apply

    def slow_apply(self, conn, batch):
        writing.set()
        time.sleep(0.4)
        return original_apply(self, conn, batch)

    monkeypatch.setattr(Writer, "_apply", slow_apply)
    w.start()
    try:
        w.submit(
            *q_insert_session(
                session_id=99, client_id=None, device_label="w", modes=["audio"],
                duration_s=5, byte_budget=1, bytes_estimate=1, remote_addr=None,
                client_version=None, grant_id=None,
            )
        )
        # The item leaves the queue within milliseconds; the commit is 400 ms behind it.
        deadline = time.monotonic() + 2.0
        while w.depth and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not w.depth, "the item never left the queue, so the race was not reproduced"
        assert not writing.wait(0.0) or writing.is_set()

        assert w.flush(timeout=5.0), "flush must return True once the row is committed"
        repo = Repository(db_path)
        try:
            assert repo.session(99) is not None, "flush returned before the row was committed"
        finally:
            repo.close()
    finally:
        w.stop()
