"""Phase 0 gate: the HTTP surface answers without touching I/O, and security headers are present."""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.server import create_app
from src.state import STATE


@pytest.fixture
async def client() -> TestClient:
    app = create_app()
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_health_is_200_and_needs_no_auth(client: TestClient) -> None:
    resp = await client.get("/health")
    assert resp.status == 200
    assert await resp.json() == {"status": "ok"}


async def test_health_does_no_io(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe must never be blocked by SQLite or a full disk."""

    def explode(*_a, **_kw):
        raise AssertionError("/health must not read state or disk")

    monkeypatch.setattr(STATE, "snapshot", explode)
    resp = await client.get("/health")
    assert resp.status == 200


async def test_status_reports_instrument_counters(client: TestClient) -> None:
    resp = await client.get("/api/status")
    assert resp.status == 200
    body = await resp.json()
    for key in (
        "admission_state",
        "uptime_s",
        "instrument_age_s",
        "counters",
        "queue_depths",
        "rxq_dropped",
        "ring_dropped",
        "echo_suppressed",
        "echo_tx_dropped",
        "server_time_wall",
        "server_time_mono",
    ):
        assert key in body, key
    assert body["admission_state"] in {"closed", "armed", "killed"}


async def test_security_headers_present(client: TestClient) -> None:
    resp = await client.get("/health")
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    # Version-free: the default advertises the exact Python and aiohttp versions.
    assert resp.headers["Server"] == "connectiondoctor"


async def test_cross_site_write_is_refused() -> None:
    async def write(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app = create_app([("POST", "/api/thing", write)])
    async with TestClient(TestServer(app)) as client:
        ok = await client.post("/api/thing", headers={"Sec-Fetch-Site": "same-origin"})
        assert ok.status == 200
        bad = await client.post("/api/thing", headers={"Sec-Fetch-Site": "cross-site"})
        assert bad.status == 403
        wrong_origin = await client.post(
            "/api/thing", headers={"Origin": "https://evil.example"}
        )
        assert wrong_origin.status == 403


async def test_no_route_returns_404_not_a_traceback(client: TestClient) -> None:
    resp = await client.get("/api/does-not-exist")
    assert resp.status == 404
