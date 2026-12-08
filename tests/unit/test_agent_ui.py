"""The UI server: loopback only, one state file, no dependencies.

The tests here are about refusals, because the UI's risks are all of the "quietly allowed" kind:
binding to a routable address, serving a file outside its directory, or reaching a CDN that cannot
load when the network is broken.
"""

from __future__ import annotations

import json
import socket
import urllib.request

import pytest

from client.connectiondoctor_agent.ui_server import (
    CSP,
    UI_DIR,
    UIServer,
    is_loopback,
    serve,
    serve_in_thread,
    url_for,
)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def ui(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "state": "STALL",
                "label": "owner-laptop",
                "server": "https://doctor.9d3.de",
                "verdict": "A:path B:beyond-gateway up:silent down:unobserved mode:not-observed",
                "provisional": True,
                "layers": [{"name": "echo", "state": "silent", "age_s": 0.3, "detail": ""}],
                "notes": ["the send ledger has a 3027 ms hole"],
                "counters": {"timer_floor": {"resolution_ns": 200, "roundtrip_p50_ns": 26000}},
            }
        )
    )
    server, thread = serve_in_thread(state, port=free_port())
    try:
        yield server, url_for(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def get(url: str) -> tuple[int, dict, bytes]:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, dict(response.headers), response.read()


# ---------------------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------------------

def test_a_non_loopback_bind_is_refused() -> None:
    """This page shows a device's diagnostic state; it must never be reachable from the network."""
    for host in ("0.0.0.0", "192.168.1.10", "::"):
        assert is_loopback(host) is False
        with pytest.raises(ValueError, match="loopback only"):
            serve("state.json", host=host, port=0)


def test_the_default_bind_is_loopback(tmp_path) -> None:
    server = serve(tmp_path / "state.json", port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_a_path_outside_the_ui_directory_is_not_served(ui) -> None:
    _, base = ui
    for path in ("/../../credentials.py", "/..%2f..%2fui_server.py", "/app.css/../../../x"):
        try:
            status, _, _ = get(base + path.lstrip("/"))
        except urllib.error.HTTPError as exc:
            status = exc.code
        assert status == 404, f"{path} must not be served"


def test_an_unknown_extension_is_not_served(ui) -> None:
    _, base = ui
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        get(base + "ui_server.py")
    assert excinfo.value.code == 404


# ---------------------------------------------------------------------------------------
# What it does serve
# ---------------------------------------------------------------------------------------

def test_the_page_is_served_with_a_strict_csp(ui) -> None:
    _, base = ui
    status, headers, body = get(base)
    assert status == 200
    assert headers["Content-Security-Policy"] == CSP
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert b"ConnectionDoctor" in body


def test_state_json_is_passed_through(ui) -> None:
    _, base = ui
    status, headers, body = get(base + "state.json")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    payload = json.loads(body)
    assert payload["state"] == "STALL"
    assert "mode:not-observed" in payload["verdict"]


def test_a_missing_state_file_is_a_state_not_a_500(tmp_path) -> None:
    """The UI must render "the agent has not started" rather than failing to load."""
    server, thread = serve_in_thread(tmp_path / "absent.json", port=free_port())
    try:
        _, _, body = get(url_for(server) + "state.json")
        payload = json.loads(body)
        assert payload["state"] == "STARTING"
        assert "has not written a state file" in " ".join(payload["notes"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_a_corrupt_state_file_is_reported_as_such(tmp_path) -> None:
    state = tmp_path / "state.json"
    state.write_text("{not json")
    server, thread = serve_in_thread(state, port=free_port())
    try:
        _, _, body = get(url_for(server) + "state.json")
        assert json.loads(body)["state"] == "ERROR"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_every_asset_needed_offline_exists() -> None:
    """A page that needs a CDN cannot diagnose a broken connection."""
    for name in ("index.html", "app.css", "app.js", "icons.svg"):
        assert (UI_DIR / name).is_file(), f"{name} is required for an offline page"


def test_no_asset_references_an_external_host() -> None:
    """Assets only: the fixtures directory is data, and its state legitimately names a server URL.

    `iterdir()` includes directories, and reading one raises PermissionError -- which failed the whole
    suite rather than testing anything. The fixtures' own server URL is the real server this device
    talks to, not an external host referenced by the page.
    """
    for path in UI_DIR.iterdir():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("<!--") or "xmlns=" in stripped:
                continue
            assert "http://" not in stripped and "https://" not in stripped, (
                f"{path.name} references an external host: {stripped[:80]}"
            )


def test_the_page_never_claims_a_verdict_it_does_not_have() -> None:
    """The UI must not invent an A/B/C line when the agent reports none."""
    script = (UI_DIR / "app.js").read_text(encoding="utf-8")
    assert "verdictBlock.hidden = true" in script
    assert "A:path" not in script, "the UI must render a verdict, never fabricate one"
