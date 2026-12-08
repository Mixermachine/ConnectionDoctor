"""Phase 6 gate: retention prunes what it says, and the preview prunes nothing.

The failure this is written against is specific. `streams`, `registrations` and `session_keys` declare
`ON DELETE CASCADE`, but `buckets_1s`, `gap_events` and `send_ledger` declare **no foreign key at
all**. A prune built on `DELETE FROM sessions` would delete almost nothing of substance, report
success, and leave the database growing — so the size cap would never be met and nobody would notice
until the disk filled.
"""

from __future__ import annotations

import time

import pytest

from src.services.retention import Policy, apply, live_bytes, preview
from src.storage.db import init_db
from src.storage.repository import q_insert_bucket, q_insert_gap, q_insert_session


def connect(tmp_path):
    from src.storage.repository import Repository

    path = str(tmp_path / "retention.sqlite3")
    init_db(path).close()
    return Repository(path)


def add_session(repo, session_id: int, *, age_days: float, state="stopped", buckets=3) -> None:
    ended = time.time() - age_days * 86_400
    conn = repo._conn
    sql, params = q_insert_session(
        session_id=session_id,
        client_id=None,
        device_label="laptop",
        modes=["audio"],
        duration_s=60,
        byte_budget=10**9,
        bytes_estimate=10**6,
        remote_addr="192.0.2.10",
        client_version="test",
        grant_id="g-1",
    )
    conn.execute(sql, params)
    conn.execute(
        "UPDATE sessions SET state = ?, created_at = ?, closed_at = ? WHERE session_id = ?",
        (state, ended - 60, ended if state != "active" else None, session_id),
    )
    for i in range(buckets):
        sql, params = q_insert_bucket(
            row={
                "session_id": session_id, "stream_id": 1, "direction": "up", "family": "v4",
                "bucket_ts": int(ended) + i, "rx": 50, "expected": 50, "lost": 0,
                "duplicates": 0, "reordered": 0, "rxq_dropped": 0, "ring_dropped": 0,
                "mode_measured": 1,
            }
        )
        conn.execute(sql, params)
    sql, params = q_insert_gap(
        row={
            "session_id": session_id, "stream_id": 1, "direction": "up", "family": "v4",
            "mode_name": "audio", "start_ts": float(int(ended) + 1), "end_ts": float(int(ended) + 2),
            "duration_ms": 1000.0, "axis_a": "unattributed", "confidence": "provisional",
            "closed_by_late_packet": 0, "evidence": None,
        }
    )
    conn.execute(sql, params)
    conn.commit()


def counts(repo) -> dict[str, int]:
    conn = repo._conn
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in ("sessions", "buckets_1s", "gap_events", "send_ledger")
    }


def test_the_preview_mutates_nothing(tmp_path) -> None:
    repo = connect(tmp_path)
    try:
        add_session(repo, 1, age_days=30)
        before = counts(repo)
        result = preview(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        assert counts(repo) == before, "a preview must not delete anything"
        assert result["mutates_nothing"] is True
        assert result["age"]["sessions"] == 1
        assert result["age"]["child_rows"]["buckets_1s"] == 3
    finally:
        repo.close()


def test_an_old_session_is_deleted_with_its_children(tmp_path) -> None:
    """Without explicit child deletion the buckets survive the session: the whole point."""
    repo = connect(tmp_path)
    try:
        add_session(repo, 1, age_days=30)
        assert counts(repo)["buckets_1s"] == 3

        result = apply(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        assert result["deleted_sessions"] == 1
        after = counts(repo)
        assert after["sessions"] == 0
        assert after["buckets_1s"] == 0, "orphaned buckets would defeat the size cap"
        assert after["gap_events"] == 0
        assert result["child_rows"]["buckets_1s"] == 3
    finally:
        repo.close()


def test_a_recent_session_is_kept(tmp_path) -> None:
    repo = connect(tmp_path)
    try:
        add_session(repo, 2, age_days=1)
        result = apply(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        assert result["deleted_sessions"] == 0
        assert counts(repo)["sessions"] == 1
    finally:
        repo.close()


def test_an_active_session_is_never_deleted_however_old(tmp_path) -> None:
    """A capture in progress is the only thing this instrument exists to produce."""
    repo = connect(tmp_path)
    try:
        add_session(repo, 3, age_days=90, state="active")
        result = preview(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        assert result["age"]["sessions"] == 0
        apply(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        assert counts(repo)["sessions"] == 1
        assert "sessions in state 'active'" in result["never_touched"]
    finally:
        repo.close()


def test_the_size_cap_is_enforced_against_live_pages(tmp_path) -> None:
    """The cap is measured, not estimated: the file does not shrink without VACUUM.

    The assertion is about the mechanism, not about a specific byte total: page granularity means a
    deletion frees whole pages, and a cap below the schema's own footprint is unreachable by
    construction. So this checks that the loop deletes something, that live bytes actually fall, and
    that `under_cap` agrees with the measurement rather than with the loop's intention.
    """
    repo = connect(tmp_path)
    try:
        for session_id in range(10, 20):
            add_session(repo, session_id, age_days=1, buckets=50)
        before = live_bytes(repo._conn)
        cap = before - 4096  # one page under the current footprint

        result = apply(repo._conn, Policy(retention_days=365, retention_bytes=cap))
        after = live_bytes(repo._conn)
        assert result["deleted_by_size"] >= 1, "the cap must actually remove something"
        assert after < before, "live bytes must fall, or the loop is not freeing anything"
        assert result["under_cap"] == (after <= cap), "the report must match the measurement"
        assert result["deleted_by_age"] == 0, "these sessions are well inside the age limit"
    finally:
        repo.close()


def test_a_cap_larger_than_the_data_deletes_nothing_by_size(tmp_path) -> None:
    repo = connect(tmp_path)
    try:
        add_session(repo, 25, age_days=1)
        result = apply(repo._conn, Policy(retention_days=365, retention_bytes=5 * 1024**3))
        assert result["deleted_by_size"] == 0
        assert result["under_cap"] is True
        assert counts(repo)["sessions"] == 1
    finally:
        repo.close()


def test_the_size_loop_stops_when_nothing_may_be_deleted(tmp_path) -> None:
    """An active session cannot be pruned, so the loop must end rather than spin."""
    repo = connect(tmp_path)
    try:
        add_session(repo, 30, age_days=1, state="active", buckets=50)
        result = apply(repo._conn, Policy(retention_days=365, retention_bytes=1))
        assert result["deleted_sessions"] == 0
        assert result["under_cap"] is False, "the report must not claim a cap it did not reach"
    finally:
        repo.close()


def test_deleting_a_session_leaves_no_rows_in_any_child_table(tmp_path) -> None:
    """Stated as its own test because this is the bug that would have shipped."""
    repo = connect(tmp_path)
    try:
        add_session(repo, 40, age_days=30)
        apply(repo._conn, Policy(retention_days=7, retention_bytes=5 * 1024**3))
        for table in ("buckets_1s", "gap_events", "send_ledger"):
            left = repo._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert left == 0, f"{table} still holds rows for a deleted session"
    finally:
        repo.close()


@pytest.mark.parametrize("days", [0.0, 7.0, 365.0])
def test_the_cutoff_follows_the_policy(tmp_path, days) -> None:
    repo = connect(tmp_path)
    try:
        add_session(repo, 50, age_days=30)
        result = preview(repo._conn, Policy(retention_days=days, retention_bytes=5 * 1024**3))
        expected = 1 if days <= 30 else 0
        assert result["age"]["sessions"] == expected
    finally:
        repo.close()


# -- the HTTP surface ------------------------------------------------------


async def test_the_preview_route_returns_usage_and_mutates_nothing(tmp_path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from src.api.routes_sessions import ROUTES
    from src.api.server import create_app
    from src.services.clients import ClientRegistry, hash_token

    repo = connect(tmp_path)
    registry = ClientRegistry(str(tmp_path / "retention.sqlite3"),
                              bootstrap_admin_sha256=hash_token("boot"))
    _, admin = registry.create(label="admin", scope="admin", created_by="test")
    app = create_app(ROUTES)
    app["repository"] = repo
    app["registry"] = registry
    app["settings"] = type("S", (), {"retention_days": 7.0,
                                     "retention_bytes": 5 * 1024**3})()
    try:
        add_session(repo, 60, age_days=30)
        before = counts(repo)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/admin/retention",
                                    headers={"Authorization": f"Bearer {admin}"})
            assert resp.status == 200
            body = await resp.json()
            assert body["mutates_nothing"] is True
            assert body["age"]["sessions"] == 1
            assert body["usage"]["sessions"] == 1
        assert counts(repo) == before, "the preview route deleted something"
    finally:
        registry.close()
        repo.close()


async def test_pruning_without_the_confirmation_is_refused(tmp_path) -> None:
    """The confirmation is checked server-side: a browser check is a courtesy, not a guard."""
    from aiohttp.test_utils import TestClient, TestServer

    from src.api.routes_sessions import ROUTES
    from src.api.server import create_app
    from src.services.clients import ClientRegistry, hash_token

    repo = connect(tmp_path)
    registry = ClientRegistry(str(tmp_path / "retention.sqlite3"),
                              bootstrap_admin_sha256=hash_token("boot"))
    _, admin = registry.create(label="admin", scope="admin", created_by="test")
    app = create_app(ROUTES)
    app["repository"] = repo
    app["registry"] = registry
    app["settings"] = type("S", (), {"retention_days": 7.0,
                                     "retention_bytes": 5 * 1024**3})()
    try:
        add_session(repo, 61, age_days=30)
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/admin/retention/prune",
                                     headers={"Authorization": f"Bearer {admin}"},
                                     json={"confirm": "yes"})
            assert resp.status == 400
            assert (await resp.json())["code"] == "confirmation_required"
        assert counts(repo)["sessions"] == 1, "a refused prune deleted data"

        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/admin/retention/prune",
                                     headers={"Authorization": f"Bearer {admin}"},
                                     json={"confirm": "prune"})
            assert resp.status == 200
            body = await resp.json()
            assert body["deleted_sessions"] == 1
        assert counts(repo)["sessions"] == 0

        # The prune leaves a trace.
        rows = repo._conn.execute(
            "SELECT action, outcome FROM admin_audit WHERE action = 'retention.prune'"
        ).fetchall()
        assert rows and rows[0]["outcome"] == "ok"
    finally:
        registry.close()
        repo.close()


def test_the_loop_reads_settings_that_exist() -> None:
    """The loop used `settings.retention_days`, which did not exist: the timer would have crashed.

    Only `raw_retention_*` was defined, for the deferred raw-upload queue. This asserts the names the
    loop and the route actually use are present on the real settings object.
    """
    from config.settings import settings

    for name in ("retention_days", "retention_bytes", "retention_interval_s"):
        assert hasattr(settings, name), f"settings.{name} is read by the retention loop"
    assert settings.retention_days == 7
    assert settings.retention_bytes == 5 * 1024**3
    assert settings.retention_interval_s >= 60


def test_the_hourly_timer_is_wired_into_the_service() -> None:
    """A prune that is never scheduled is a policy nobody enforces."""
    import pathlib

    source = pathlib.Path("src/main.py").read_text(encoding="utf-8")
    assert "async def retention_loop" in source
    assert 'self.add_task(self.retention_loop(), "cd-retention")' in source
    assert "apply_prune(repository._conn, policy)" in source


def test_a_stopped_session_is_marked_stopped_in_the_database(tmp_path) -> None:
    """`q_set_session_state` was defined and never called, so every row stayed `active` forever.

    That is why retention could not prune anything: every finished session still looked in progress.
    """
    from src.services.manager import SessionService
    from src.services.sessions import Admission, ModeRequest
    from src.storage.writer import Writer

    path = str(tmp_path / "state.sqlite3")
    init_db(path).close()
    writer = Writer(path, flush_interval_ms=10)
    writer.start()
    try:
        admission = Admission(max_sessions_global=4)
        admission.arm(ttl_s=600, max_sessions=4, byte_budget=10**9, allowed_modes=("audio",))
        service = SessionService(admission=admission, writer=writer, master_key=b"k" * 32)
        payload, status = service.request_session(
            device_label="laptop", client_id=1,
            modes=[ModeRequest(name="audio", families=("v4",), rate_hz=50)], duration_s=60,
        )
        assert status == 201
        session_id = payload["session_id"]

        service.stop(session_id, actor="test")
        assert writer.flush(timeout=5.0)

        from src.storage.repository import Repository

        repo = Repository(path)
        try:
            row = repo.session(session_id)
            assert row is not None
            assert row.state == "stopped", "a finished session must not still say active"
            assert row.closed_at is not None
        finally:
            repo.close()
    finally:
        writer.stop()


def test_expiry_persists_the_expired_state(tmp_path) -> None:
    from src.services.manager import SessionService
    from src.services.sessions import Admission, ModeRequest
    from src.storage.writer import Writer

    path = str(tmp_path / "expire.sqlite3")
    init_db(path).close()
    writer = Writer(path, flush_interval_ms=10)
    writer.start()
    try:
        admission = Admission(max_sessions_global=4)
        admission.arm(ttl_s=600, max_sessions=4, byte_budget=10**9, allowed_modes=("audio",))
        service = SessionService(admission=admission, writer=writer, master_key=b"k" * 32)
        payload, status = service.request_session(
            device_label="laptop", client_id=1,
            modes=[ModeRequest(name="audio", families=("v4",), rate_hz=50)], duration_s=1,
        )
        assert status == 201
        session_id = payload["session_id"]
        # Expire by asking the admission layer directly, rather than sleeping in a unit test.
        expired = service.expire_sessions(now=time.time() + 3600)
        assert writer.flush(timeout=5.0)
        assert expired == [session_id]

        from src.storage.repository import Repository

        repo = Repository(path)
        try:
            row = repo.session(session_id)
            assert row is not None and row.state == "expired"
        finally:
            repo.close()
    finally:
        writer.stop()
