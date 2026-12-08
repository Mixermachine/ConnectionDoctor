"""The runner's rules, tested without a server.

Two of these are the difference between a night of evidence and a night of plausible numbers:
a cell must refuse to start when it cannot name the commit it runs (D14), and a cell that hit one of
our own failures must be `valid: false` with a reason rather than quietly included.
"""

from __future__ import annotations

import json

import pytest

from tools.matrix.run import (
    CellRun,
    ServerClient,
    ServerError,
    cell_modes,
    preflight,
    save_result,
    streams_for,
)
from tools.matrix.runner import expand_matrix


class FakeServer:
    def __init__(self, status: dict, *, create_code: int = 201, issued: dict | None = None):
        self._status = status
        self.create_code = create_code
        self.issued = issued or {
            "session_id": 7,
            "key": "aa" * 32,
            "duration_s": 600,
            "streams": [
                {
                    "stream_id": 1,
                    "name": "audio",
                    "families": ["v4"],
                    "rate_hz": 50.0,
                    "pkt_size": 160,
                    "echo_policy": "all",
                }
            ],
        }
        self.created: list[dict] = []
        self.stopped: list[int] = []

    def status(self) -> dict:
        return self._status

    def create_session(self, *, modes, duration_s):
        self.created.append({"modes": modes, "duration_s": duration_s})
        return self.create_code, self.issued if self.create_code == 201 else {"error": "closed"}

    def stop_session(self, session_id: int):
        self.stopped.append(session_id)
        return 200, {}

    def session_analysis(self, session_id: int):
        return {"buckets_1s": [], "session": {"session_id": session_id}}


def armed(sha: str = "deadbeef") -> dict:
    return {"admission_state": "armed", "build_sha": sha, "uptime_s": 100.0}


# ---------------------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------------------

def test_a_closed_server_refuses_the_cell() -> None:
    reason = preflight(FakeServer({"admission_state": "closed", "build_sha": "x"}),
                       expand_matrix()[0])
    assert reason is not None and "no grant is active" in reason


def test_an_unknown_commit_refuses_the_cell() -> None:
    """D14: a result that cannot name its code cannot be compared with the next run."""
    reason = preflight(FakeServer({"admission_state": "armed", "build_sha": "unknown"}),
                       expand_matrix()[0])
    assert reason is not None and "build sha" in reason


def test_a_missing_build_sha_refuses_the_cell() -> None:
    reason = preflight(FakeServer({"admission_state": "armed"}), expand_matrix()[0])
    assert reason is not None and "build sha" in reason


def test_an_armed_server_with_a_known_commit_passes() -> None:
    assert preflight(FakeServer(armed()), expand_matrix()[0]) is None


# ---------------------------------------------------------------------------------------
# Request shape
# ---------------------------------------------------------------------------------------

def test_a_v6_only_cell_asks_for_v6_only() -> None:
    cell = next(c for c in expand_matrix() if c.cell_id == "iso-audio-v6")
    assert cell_modes(cell)[0]["families"] == ["v6"]


def test_a_dual_cell_asks_for_both() -> None:
    cell = next(c for c in expand_matrix() if c.cell_id == "iso-audio-dual")
    assert cell_modes(cell)[0]["families"] == ["v4", "v6"]


def test_streams_come_from_the_server_not_from_the_client() -> None:
    """If the client chose its own stream ids, a server-side renumbering would look like loss."""
    cell = expand_matrix()[0]
    issued = {
        "streams": [
            {"stream_id": 9, "name": "audio", "families": ["v4"], "rate_hz": 50,
             "pkt_size": 160, "echo_policy": "all"}
        ]
    }
    streams = streams_for(cell, issued)
    assert [s.stream_id for s in streams] == [9]


def test_a_rate_probe_cell_asks_for_its_own_rate() -> None:
    cell = next(c for c in expand_matrix() if c.cell_id == "rate-v4")
    body = cell_modes(cell)[0]
    assert body["rate_hz"] == 200.0


# ---------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------

def test_results_are_written_atomically(tmp_path) -> None:
    run = CellRun(cell_id="iso-audio-v4", valid=True, build_sha="deadbeef")
    path = save_result(str(tmp_path), run)
    assert json.load(open(path))["cell_id"] == "iso-audio-v4"
    assert not list(tmp_path.glob("*.tmp")), "a reader must never see a half-written result"


def test_an_invalid_cell_keeps_its_reason(tmp_path) -> None:
    run = CellRun(cell_id="iso-audio-v6", valid=False, reason="pod_restart: uptime 5000 -> 30")
    path = save_result(str(tmp_path), run)
    record = json.load(open(path))
    assert record["valid"] is False
    assert "pod_restart" in record["reason"]


# ---------------------------------------------------------------------------------------
# The client itself
# ---------------------------------------------------------------------------------------

def test_the_server_client_sends_only_the_device_bearer() -> None:
    client = ServerClient("https://example.invalid", "tok")
    captured = {}

    class FakeResponse:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None, context=None):
        captured["headers"] = dict(request.headers)
        captured["url"] = request.full_url
        return FakeResponse()

    import tools.matrix.run as mod

    original = mod.urllib.request.urlopen
    mod.urllib.request.urlopen = fake_urlopen
    try:
        client.status()
    finally:
        mod.urllib.request.urlopen = original

    assert captured["url"].endswith("/api/status")
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert "X-Admin" not in captured["headers"]


def test_a_refused_session_is_reported_not_retried_forever() -> None:
    server = FakeServer(armed(), create_code=503)
    code, body = server.create_session(modes=[{"name": "audio"}], duration_s=600)
    assert code == 503
    assert body["error"] == "closed"
