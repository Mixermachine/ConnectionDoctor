"""Gate 0: the admin read API, and the identity it is supposed to make checkable.

Why these routes exist at all: analysing a 10-minute run by `kubectl exec` + sqlite3 is not
reproducible by the owner, and cannot be re-run against stored data. The cost of that convenience is
that the API now exposes measurement history, so three things must be true:

1. **Admin scope only.** A device token gets 403, not 401 — scope is not existence, and the refusal
   shape is already uniform elsewhere.
2. **Bounded.** `limit` is clamped, because an unbounded LIMIT on a bucket table is a memory
   exhaustion, and the caller supplies the number.
3. **The accounting identity is computed server-side.** If `sum(buckets.rx) + ring_dropped` does not
   match what was accepted, the run is not analysable — and the API should say so with numbers
   rather than let an analyser silently divide by a wrong total.
"""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.api.server import create_app
from src.api.routes_sessions import ROUTES
from src.services.clients import ClientRegistry, hash_token
from src.storage.db import init_db
from src.storage.repository import Repository
from src.storage.writer import Writer

MASTER = b"m" * 32


class Store:
    """A real database with one session, two streams, buckets, a gap and a registration."""

    def __init__(self, tmp_path) -> None:
        self.db_path = str(tmp_path / "cd.sqlite3")
        init_db(self.db_path).close()
        self.writer = Writer(self.db_path, flush_interval_ms=10)
        self.writer.start()
        self.repository = Repository(self.db_path)
        self.registry = ClientRegistry(
            self.db_path, bootstrap_admin_sha256=hash_token("bootstrap")
        )
        # The registry mints the token and returns it once; the plaintext is never stored.
        _, self.admin_token = self.registry.create(
            label="admin", scope="admin", created_by="test"
        )
        _, self.device_token = self.registry.create(
            label="laptop", scope="request", created_by="test"
        )
        self.session_id = 4242
        self._seed()

    def _seed(self) -> None:
        from src.storage.repository import q_insert_session, q_insert_stream

        assert self.writer.submit(
            *q_insert_session(
                session_id=self.session_id,
                client_id=None,
                device_label="laptop",
                modes=["audio"],
                duration_s=600,
                byte_budget=10**9,
                bytes_estimate=10**6,
                remote_addr="192.0.2.10",
                client_version="test",
                grant_id="g-abc",
            )
        )
        for stream_id in (1, 2):
            assert self.writer.submit(
                *q_insert_stream(
                    session_id=self.session_id,
                    stream_id=stream_id,
                    mode_name="audio",
                    rate_hz=50.0,
                    payload_len=160,
                    families=("v4", "v6"),
                    echo_policy="all",
                    is_spare=False,
                )
            )
        # 3 seconds x 2 streams x 2 families; stream 2 v6 dropped two in our own ring.
        rows = []
        for second in range(3):
            for stream_id in (1, 2):
                for family in ("v4", "v6"):
                    ring = 2 if (stream_id == 2 and family == "v6" and second == 1) else 0
                    rows.append(
                        {
                            "session_id": self.session_id,
                            "stream_id": stream_id,
                            "direction": "up",
                            "family": family,
                            "bucket_ts": 1_700_000_000 + second,
                            "rx": 50 - ring,
                            "expected": 50,
                            "lost": 0,
                            "duplicates": 0,
                            "reordered": 0,
                            "rxq_dropped": 0,
                            "ring_dropped": ring,
                            "mode_measured": 1,
                        }
                    )
        from src.storage.repository import q_insert_bucket

        for row in rows:
            assert self.writer.submit(*q_insert_bucket(row=row))
        assert self.writer.flush(timeout=5.0)

    def close(self) -> None:
        self.writer.stop()
        self.repository.close()
        self.registry.close()


@pytest.fixture()
async def client(tmp_path):
    store = Store(tmp_path)
    app = create_app(ROUTES)
    app["registry"] = store.registry
    app["repository"] = store.repository
    try:
        async with TestClient(TestServer(app)) as c:
            yield c, store
    finally:
        store.close()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------------------

async def test_listing_sessions_requires_an_admin_token(client) -> None:
    c, store = client
    assert (await c.get("/api/admin/sessions")).status == 401
    resp = await c.get("/api/admin/sessions", headers=auth(store.device_token))
    assert resp.status == 403, "a device token must not read other devices' sessions"


async def test_analysis_requires_an_admin_token(client) -> None:
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis", headers=auth(store.device_token)
    )
    assert resp.status == 403


async def test_unknown_session_is_404_not_empty(client) -> None:
    c, store = client
    resp = await c.get("/api/admin/sessions/999/analysis", headers=auth(store.admin_token))
    assert resp.status == 404


# ---------------------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------------------

async def test_limit_is_clamped_both_ways(client) -> None:
    c, store = client
    resp = await c.get(
        "/api/admin/sessions?limit=100000", headers=auth(store.admin_token)
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["limit"] == 200, "the caller may not choose an unbounded page"

    resp = await c.get("/api/admin/sessions?limit=-5", headers=auth(store.admin_token))
    body = await resp.json()
    assert body["limit"] == 1

    resp = await c.get("/api/admin/sessions?limit=junk", headers=auth(store.admin_token))
    body = await resp.json()
    assert body["limit"] == 50, "a malformed limit falls back, it does not 500"


async def test_analysis_reports_when_it_truncated(client) -> None:
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis?limit=2",
        headers=auth(store.admin_token),
    )
    assert resp.status == 200
    body = await resp.json()
    assert len(body["buckets_1s"]) == 2
    assert body["identity"]["buckets_truncated"] is True, (
        "a truncated bucket list must say so; an analyser that cannot tell will under-count"
    )


# ---------------------------------------------------------------------------------------
# Content and the identity
# ---------------------------------------------------------------------------------------

async def test_analysis_carries_the_identity_and_the_evidence(client) -> None:
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis", headers=auth(store.admin_token)
    )
    assert resp.status == 200
    body = await resp.json()

    assert body["session"]["session_id"] == store.session_id
    assert body["session"]["grant_id"] == "g-abc"
    assert len(body["streams"]) == 2
    assert len(body["buckets_1s"]) == 12
    assert body["registrations"] == []  # nothing pinned in this fixture, and [] is not an error

    identity = body["identity"]
    # 3 seconds x 2 streams x 2 families x 50, minus the 2 we dropped in our own ring.
    assert identity["bucket_rx_sum"] == 12 * 50 - 2
    assert identity["bucket_ring_dropped_sum"] == 2
    assert identity["per_stream"]["2:v6"] == {"rx": 148, "ring_dropped": 2}
    assert identity["buckets_truncated"] is False


async def test_since_ts_filters_without_changing_the_shape(client) -> None:
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis?since_ts=1700000002",
        headers=auth(store.admin_token),
    )
    body = await resp.json()
    assert len(body["buckets_1s"]) == 4, "one second x two streams x two families"
    assert all(b["bucket_ts"] >= 1_700_000_000 + 2 for b in body["buckets_1s"])


async def test_a_bad_since_ts_is_400_not_a_traceback(client) -> None:
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis?since_ts=yesterday",
        headers=auth(store.admin_token),
    )
    assert resp.status == 400


async def test_analysis_is_not_cached(client) -> None:
    """Measurement history must never be served from a cache: a stale run is a wrong run."""
    c, store = client
    resp = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis", headers=auth(store.admin_token)
    )
    assert resp.headers["Cache-Control"] == "no-store"


async def test_listing_returns_newest_first(client) -> None:
    c, store = client
    resp = await c.get("/api/admin/sessions", headers=auth(store.admin_token))
    body = await resp.json()
    assert body["count"] == 1
    assert body["sessions"][0]["device_label"] == "laptop"
    assert json.loads(json.dumps(body["sessions"][0]["modes"])) == ["audio"]


# ---------------------------------------------------------------------------------------
# The device route: a runner must not need an admin credential to read its own evidence
# ---------------------------------------------------------------------------------------

async def test_a_device_can_read_its_own_finished_session(client) -> None:
    c, store = client
    # The fixture session belongs to label "laptop"; the device token is for label "laptop".
    resp = await c.get(
        f"/api/sessions/{store.session_id}/analysis", headers=auth(store.device_token)
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["session"]["session_id"] == store.session_id
    assert body["identity"]["bucket_rx_sum"] == 12 * 50 - 2


async def test_a_device_cannot_read_someone_elses_session(client) -> None:
    """404, not 403: 'not yours' must be indistinguishable from 'not there'."""
    c, store = client
    _, other = store.registry.create(label="other-laptop", scope="request", created_by="test")
    resp = await c.get(
        f"/api/sessions/{store.session_id}/analysis", headers=auth(other)
    )
    assert resp.status == 404


async def test_the_device_analysis_matches_the_admin_analysis(client) -> None:
    """One shape, two callers. Drift here would be invisible until two reports disagreed."""
    c, store = client
    mine = await c.get(
        f"/api/sessions/{store.session_id}/analysis", headers=auth(store.device_token)
    )
    theirs = await c.get(
        f"/api/admin/sessions/{store.session_id}/analysis", headers=auth(store.admin_token)
    )
    assert (await mine.json()) == (await theirs.json())


async def test_the_device_route_requires_a_token_at_all(client) -> None:
    c, store = client
    resp = await c.get(f"/api/sessions/{store.session_id}/analysis")
    assert resp.status == 401


async def test_me_reports_the_tokens_own_identity(client) -> None:
    """`enroll` needs to confirm what a token is without being able to enumerate anything else."""
    c, store = client
    resp = await c.get("/api/me", headers=auth(store.device_token))
    assert resp.status == 200
    body = await resp.json()
    assert body["label"] == "laptop"
    assert body["scope"] == "request"
    assert body["client_id"] is not None


async def test_me_requires_a_token_and_never_echoes_it(client) -> None:
    c, store = client
    assert (await c.get("/api/me")).status == 401
    resp = await c.get("/api/me", headers=auth(store.device_token))
    body = await resp.text()
    assert store.device_token not in body


async def test_a_revoked_token_is_refused_by_me(client) -> None:
    """A revoked device must look revoked, not like a network failure."""
    c, store = client
    _, token = store.registry.create(label="doomed", scope="request", created_by="test")
    client_id = store.registry.authenticate(token).client_id
    store.registry.revoke(client_id, actor="test")
    resp = await c.get("/api/me", headers=auth(token))
    assert resp.status == 401


async def test_the_arming_ui_is_told_which_modes_do_nothing(client) -> None:
    """The console renders its mode checkboxes from this endpoint, so the honesty has to live here.

    `ws` and `control` have no implementation behind them (finding F1). If this payload called them
    available, the page would offer a checkbox that opens a window measuring nothing -- and the owner
    would read an empty report as a healthy line.
    """
    c, store = client
    resp = await c.get("/api/admin/modes", headers=auth(store.admin_token))
    assert resp.status == 200
    body = await resp.json()

    modes = {m["name"]: m for m in body["modes"]}
    assert modes["audio"]["implemented"] is True
    assert modes["ws"]["implemented"] is False
    assert modes["control"]["implemented"] is False
    assert "no server-side implementation" in modes["ws"]["note"]
    assert modes["ws"]["note"], "an unimplemented mode must carry its reason, not just a flag"

    # The presets come from the server too, so the page cannot drift from what arming accepts.
    assert body["presets"]["meeting"]


async def test_the_modes_endpoint_is_admin_only(client) -> None:
    c, store = client
    assert (await c.get("/api/admin/modes")).status == 401
    assert (await c.get("/api/admin/modes", headers=auth(store.device_token))).status == 403
