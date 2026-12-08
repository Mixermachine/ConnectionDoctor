"""The CLI's job is to refuse clearly, not to try harder.

Most of what can go wrong on a night is a *decision*: a cell that should not start, a kind that has
no implementation, a report that claims more than the results support. Those are tested here without
a server or a network.
"""

from __future__ import annotations

import json

import pytest

from tools.matrix import cli
from tools.matrix.run import CellRun
from tools.matrix.runner import Cell, expand_matrix


class FakeServer:
    def __init__(self, status=None, *, create=(201, {"session_id": 1, "key": "aa" * 32,
                                                     "duration_s": 60, "streams": []})):
        self._status = status or {"admission_state": "armed", "build_sha": "deadbeef",
                                  "uptime_s": 10.0}
        self.create = create
        self.stopped: list[int] = []

    def status(self):
        return self._status

    def create_session(self, *, modes, duration_s):
        return self.create

    def stop_session(self, session_id):
        self.stopped.append(session_id)
        return 200, {}

    def session_analysis(self, session_id):
        return {"buckets_1s": []}


def test_list_prints_every_cell_including_the_unimplemented_ones(capsys) -> None:
    assert cli.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "iso-audio-v4" in out
    assert "NOT IMPLEMENTED" in out
    assert "WebSocket" in out


def test_a_dry_run_on_a_closed_server_blocks_and_exits_2(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        cli, "ServerClient", lambda *a, **k: FakeServer({"admission_state": "closed",
                                                         "build_sha": "x"})
    )
    code = cli.main(["--server", "https://example.invalid", "--token", "t", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 2
    assert "BLOCKED" in out
    assert "no grant is active" in out


def test_a_dry_run_with_a_known_commit_passes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "ServerClient", lambda *a, **k: FakeServer())
    code = cli.main(["--server", "https://example.invalid", "--token", "t", "--dry-run"])
    assert code == 0
    assert "0 blocked" in capsys.readouterr().out


def test_an_unimplemented_cell_is_never_run() -> None:
    cell = Cell(cell_id="unimpl-ws", kind="none", modes=("ws",),
                unimplemented="no WebSocket endpoint")
    run = cli.run_cell(cell, FakeServer(), "results", base_url="https://example.invalid")
    assert run.valid is False
    assert "not implemented" in run.reason


def test_a_refused_session_keeps_the_server_reason(monkeypatch) -> None:
    server = FakeServer(create=(503, {"error": "server is closed: no grant is active"}))
    cell = next(c for c in expand_matrix(duration_s=1) if c.cell_id == "iso-audio-v4")
    run = cli.run_cell(cell, server, "results", base_url="https://example.invalid")
    assert run.valid is False
    assert "session refused" in run.reason
    assert "closed" in run.reason


def test_a_parallel_cell_does_not_double_count_sessions(monkeypatch) -> None:
    """The dispatcher creates the cell's session, then the lanes create theirs.

    Creating a second session inside the lane path would silently double the session count and make
    per-cell attribution wrong, so the first one must be stopped explicitly.
    """
    server = FakeServer()
    cell = next(c for c in expand_matrix(duration_s=1) if c.kind == "parallel")
    monkeypatch.setattr(cli, "run_parallel_cell",
                        lambda *a, **k: CellRun(cell_id=cell.cell_id, valid=True))
    cli.run_cell(cell, server, "results", base_url="https://example.invalid")
    assert server.stopped == [1], "the dispatcher's own session must be closed before the lanes run"


def test_tls_cells_do_not_need_a_session(monkeypatch) -> None:
    cell = next(c for c in expand_matrix(duration_s=1) if c.kind == "tls")
    monkeypatch.setattr(cli, "tls_handshake", lambda host, family: {"family": family, "ok": True})
    server = FakeServer()
    run = cli.run_cell(cell, server, "results", base_url="https://doctor.example")
    assert run.valid is True
    assert server.stopped == [], "a TLS probe must not create or stop a session"


def test_https_cells_are_valid_only_when_no_probe_failed(monkeypatch) -> None:
    cell = next(c for c in expand_matrix(duration_s=10) if c.kind == "https")
    monkeypatch.setattr(
        cli, "https_probe",
        lambda url, family, count, interval_s: {"family": family, "errors": 1},
    )
    run = cli.run_cell(cell, FakeServer(), "results", base_url="https://doctor.example")
    assert run.valid is False
    assert "probe" in run.reason


# ---------------------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------------------

def test_the_report_is_empty_before_anything_runs(tmp_path) -> None:
    text = cli.render_report(str(tmp_path))
    assert "No cells have been run yet" in text


def test_the_report_marks_invalid_cells_and_names_the_commit(tmp_path) -> None:
    record = CellRun(cell_id="iso-audio-v4", valid=False, reason="pod_restart: uptime reset",
                     build_sha="deadbeefcafe")
    (tmp_path / "iso-audio-v4.json").write_text(json.dumps(record.as_dict()))
    text = cli.render_report(str(tmp_path))
    assert "iso-audio-v4" in text
    assert "| NO |" in text
    assert "deadbee" in text
    assert "pod_restart" in text


def test_the_report_states_the_vantage_point_limitation(tmp_path) -> None:
    """D13: every result is Wi-Fi plus path, and the report must say so unprompted."""
    record = CellRun(cell_id="iso-audio-v6", valid=True, build_sha="deadbeef")
    (tmp_path / "iso-audio-v6.json").write_text(json.dumps(record.as_dict()))
    text = cli.render_report(str(tmp_path))
    assert "Wi-Fi plus path" in text


def test_report_needs_no_server(monkeypatch) -> None:
    def explode(*a, **k):
        raise AssertionError("the report must not contact a server")

    monkeypatch.setattr(cli, "ServerClient", explode)
    assert cli.main(["--report", "--results", "results/does-not-exist"]) == 0


# ---------------------------------------------------------------------------------------
# Families run together, spare streams are not traffic
# ---------------------------------------------------------------------------------------

def test_families_are_started_together_not_one_after_the_other() -> None:
    """The bug this pins: a sequential loop started the second family at t=duration.

    On a 600 s cell, v6 would then have been rejected in full -- and the matrix would have reported
    that IPv6 was dead, from evidence that was never collected.
    """
    import threading

    events: list[str] = []
    lock = threading.Lock()

    class FakeClient:
        def __init__(self, family: str) -> None:
            self.family = family
            self.session_id = None

        def bind(self, families):
            events.append(f"bind:{self.family}")

        def run(self, duration_s):
            with lock:
                events.append(f"run-start:{self.family}")
            # Both families must be running before either finishes.
            import time

            time.sleep(0.05)
            with lock:
                events.append(f"run-end:{self.family}")
            return {"families": {self.family: {"sent": 1}}, "stalls": 0}

        def close(self):
            events.append(f"close:{self.family}")

    def factory(**kwargs):
        return FakeClient(kwargs["family"])

    cell = Cell(cell_id="dual", kind="udp", modes=("audio",), families=("v4", "v6"),
                duration_s=1)
    stats = cli.run_families(
        cell=cell, streams=[], key=b"k" * 32, issued={"session_id": 1},
        base_url="http://localhost", ledger=None, duration_s=1,
        clock=lambda: 0.0, factory=factory,
    )
    starts = [i for i, e in enumerate(events) if e.startswith("run-start")]
    ends = [i for i, e in enumerate(events) if e.startswith("run-end")]
    assert len(starts) == 2
    assert max(starts) < min(ends), f"families ran in sequence: {events}"
    assert set(stats["per_family"]) == {"v4", "v6"}


def test_a_failing_family_does_not_hide_the_other() -> None:
    class Boom:
        def __init__(self, family):
            self.family = family
            self.session_id = None

        def bind(self, families):
            if self.family == "v6":
                raise RuntimeError("no v6 route")

        def run(self, duration_s):
            return {"families": {self.family: {"sent": 5}}, "stalls": 0}

        def close(self):
            pass

    cell = Cell(cell_id="dual", kind="udp", modes=("audio",), families=("v4", "v6"),
                duration_s=1)
    stats = cli.run_families(
        cell=cell, streams=[], key=b"k" * 32, issued={"session_id": 1},
        base_url="http://localhost", ledger=None, duration_s=1,
        clock=lambda: 0.0, factory=lambda **kw: Boom(kw["family"]),
    )
    assert "v4" in stats["per_family"], "the working family's evidence must survive"
    assert any("v6" in error for error in stats["errors"])


def test_spare_streams_are_not_sent_on() -> None:
    """A spare is failover capacity. Sending on it doubles the rate and invents a deficit."""
    from tools.matrix.run import streams_for

    cell = Cell(cell_id="c", kind="udp", modes=("audio",), families=("v4",), duration_s=1)
    issued = {
        "streams": [
            {"stream_id": 1, "name": "audio", "families": ["v4"], "rate_hz": 50,
             "pkt_size": 160, "echo_policy": "all", "is_spare": False},
            {"stream_id": 2, "name": "audio", "families": ["v4"], "rate_hz": 50,
             "pkt_size": 160, "echo_policy": "all", "is_spare": True},
        ]
    }
    assert [s.stream_id for s in streams_for(cell, issued)] == [1]


def test_the_runbook_command_shape_is_what_the_cli_accepts(monkeypatch, capsys) -> None:
    """The runbook is documentation; documentation that does not run is a lie.

    Every flag used in docs/matrix-runbook.md is exercised here, so a renamed option breaks a test
    rather than the operator's night.
    """
    monkeypatch.setattr(cli, "ServerClient", lambda *a, **k: FakeServer())

    assert cli.main(["--list"]) == 0
    assert cli.main(["--report", "--results", "results/none"]) == 0

    # --dry-run shape from the runbook
    assert cli.main(["--server", "https://x.invalid", "--token", "t", "--dry-run"]) == 0

    # --cell / --duration / --results shape from the runbook. The cell runs against a fake server
    # whose session is refused, which is the interesting path: the flags parse and the refusal is
    # reported rather than raising.
    monkeypatch.setattr(
        cli, "ServerClient",
        lambda *a, **k: FakeServer(create=(503, {"error": "closed"})),
    )
    code = cli.main(["--server", "https://x.invalid", "--token", "t", "--cell", "iso-audio-dual",
                     "--duration", "600", "--results", "results/matrix"])
    out = capsys.readouterr().out
    assert code == 0
    assert "iso-audio-dual" in out
    assert "session refused" in out


def test_the_writer_drop_counter_is_read_from_the_server_status() -> None:
    """`writer_dropped` is threaded status -> delta -> integrity veto. The middle step is the easy one
    to leave unconnected, so it is asserted directly: a status payload with a non-zero writer drop must
    reach the counters the cell runner subtracts."""

    class _Server:
        def status(self):
            return {
                "components": {
                    "receive": {"receiver": {"echo": {"echo_throttled": 2, "echo_tx_dropped": 1}}},
                    "writer": {"dropped": 7},
                }
            }

    from tools.matrix.cli import _echo_counters

    counters = _echo_counters(_Server())
    assert counters["writer_dropped"] == 7, counters
    assert counters["echo_throttled"] == 2, counters
