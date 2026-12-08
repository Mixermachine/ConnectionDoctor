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


async def test_root_serves_a_status_page_not_a_404(client: TestClient) -> None:
    """A deployed diagnostic server must not answer 404 at its own root.

    It looked "not live" in a browser purely because only `/health` and `/api/status` were routed.
    """
    resp = await client.get("/")
    assert resp.status == 200
    assert resp.content_type == "text/html"
    body = await resp.text()
    assert "ConnectionDoctor" in body
    # State must be stated in words, not implied by colour alone.
    assert "CLOSED" in body or "ARMED" in body
    assert "/health" in body and "/api/status" in body


async def test_root_page_carries_no_secrets_and_no_javascript(client: TestClient) -> None:
    body = await (await client.get("/")).text()
    assert "<script" not in body.lower(), "the page must work with JavaScript disabled"
    for forbidden in ("secret", "token", "key="):
        assert forbidden not in body.lower()


async def test_stylesheet_is_served_from_the_same_origin(client: TestClient) -> None:
    resp = await client.get("/static/style.css")
    assert resp.status == 200
    assert resp.content_type == "text/css"
    assert b"--accent" in await resp.read()


async def test_static_endpoint_refuses_traversal_and_unknown_types(client: TestClient) -> None:
    for path in ("/static/..%2Fsettings.py", "/static/pages.py", "/static/style.cssx"):
        resp = await client.get(path)
        assert resp.status == 404, path


def test_status_page_reports_the_receive_mode_it_is_actually_using() -> None:
    """'unknown' is a claim. If the server knows it runs the selector path, the page must say so."""
    from src.api.pages import render_status_page

    body = render_status_page(
        {
            "version": "0.1.0",
            "uptime_s": 90.0,
            "admission_state": "closed",
            "components": {
                "receive": {
                    "receiver": {"mode": "selector", "datagrams": 0},
                    "instruments": [
                        {"family": "v4", "rxq_available": True, "rx_clock_source": "kernel_rt"},
                        {"family": "v6", "rxq_available": False, "rx_clock_source": "userspace"},
                    ],
                },
                "writer": {"written": 0, "errors": 0, "depth": 0},
            },
        }
    )
    assert "selector" in body
    assert "drops visible" in body          # v4 has the kernel counter
    assert "drops unknown" in body          # v6 does not, and must not be called clean


def test_status_page_says_so_when_no_socket_is_bound() -> None:
    from src.api.pages import render_status_page

    body = render_status_page(
        {"version": "0.1.0", "uptime_s": 1.0, "admission_state": "closed", "components": {}}
    )
    assert "no socket bound" in body


def test_status_page_distinguishes_no_echo_from_unexercised_echo() -> None:
    """'not configured', 'never exercised' and 'sent N' are three different claims.

    Collapsing them would repeat the 'drops unknown' mistake in the other direction: a page showing
    "0 sent" for a server with no downlink would read as a clean return path.
    """
    from src.api.pages import render_status_page

    def page(echo):
        return render_status_page(
            {
                "version": "0.1.0",
                "uptime_s": 5.0,
                "admission_state": "closed",
                "components": {"receive": {"receiver": {"mode": "selector", "echo": echo}}},
            }
        )

    assert "not configured" in page(None)
    assert "never exercised" in page(
        {"echo_tx": 0, "echo_tx_dropped": 0, "echo_suppressed": 0, "families": ["v4"]}
    )
    active = page({"echo_tx": 1200, "echo_tx_dropped": 3, "echo_suppressed": 0, "families": ["v4"]})
    assert "1,200 sent" in active
    assert "3 dropped" in active
