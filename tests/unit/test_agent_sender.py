"""The send engine's contract: spares are not traffic, and suppression is not a crash.

The distinction the gate depends on: `demo_drop` keeps the process alive and the ledger open (which
must read as `client-send-stall` downstream), while killing the sender leaves an unclosed ledger
(which must read as `insufficient-attribution`). Those are different findings and different code paths.
"""

from __future__ import annotations

import pytest

from client.connectiondoctor_agent.sender import SenderConfig, SenderEngine

KEY = b"k" * 32
STREAMS = [
    {"stream_id": 1, "name": "audio", "families": ["v4"], "rate_hz": 50, "pkt_size": 160,
     "echo_policy": "all", "is_spare": False},
    {"stream_id": 2, "name": "audio", "families": ["v4"], "rate_hz": 50, "pkt_size": 160,
     "echo_policy": "all", "is_spare": True},
]


def engine(tmp_path, **overrides) -> SenderEngine:
    config = SenderConfig(
        host="127.0.0.1", port_v4=9999, port_v6=9999, families=("v4",),
        ledger_path=str(tmp_path / "send.jsonl"), **overrides,
    )
    return SenderEngine(session_id=1, key=KEY, streams=STREAMS, config=config)


def test_a_spare_stream_is_not_sent_on(tmp_path) -> None:
    e = engine(tmp_path)
    assert [s.stream_id for s in e._streams] == [1]


def test_a_session_with_no_usable_stream_is_refused_loudly(tmp_path) -> None:
    """Sending nothing quietly would look like a silent network."""
    config = SenderConfig(host="127.0.0.1", port_v4=1, port_v6=1, families=("v4",))
    with pytest.raises(ValueError, match="no non-spare stream"):
        SenderEngine(session_id=1, key=KEY,
                     streams=[dict(STREAMS[1])],  # spare only
                     config=config)


def test_suppression_is_reported_as_suppression_not_as_failure(tmp_path) -> None:
    e = engine(tmp_path, demo_drop_s=3.0)
    stats = e.stats()
    assert stats["demo_drop_s"] == 3.0


def test_the_engine_reports_per_family_counters(tmp_path) -> None:
    e = engine(tmp_path)
    stats = e.stats()
    assert "families" in stats
    assert stats["suppressed"] is False


def test_the_server_plan_wins_over_a_client_echo_flag(tmp_path) -> None:
    """A client flag must not silently override a granted policy.

    `--no-echo` belongs in the session REQUEST, so the server grants `none`; if it arrives anyway with
    a plan that says `all`, the plan is what was agreed and the engine follows it.
    """
    off = engine(tmp_path, echo=False)
    assert all(s.echo_policy == "all" for s in off._streams), "the issued plan is authoritative"


def test_the_configuration_fills_a_gap_in_the_server_plan(tmp_path) -> None:
    streams = [{"stream_id": 1, "name": "audio", "families": ["v4"], "rate_hz": 50,
                "pkt_size": 160}]  # no echo_policy in the plan
    config = SenderConfig(host="127.0.0.1", port_v4=1, port_v6=1, families=("v4",), echo=False)
    e = SenderEngine(session_id=1, key=KEY, streams=streams, config=config)
    assert e._streams[0].echo_policy == "none"


def test_the_server_plan_wins_over_the_configuration(tmp_path) -> None:
    """A server-side rate change must not be overridden by a stale client default."""
    streams = [dict(STREAMS[0], rate_hz=25.0)]
    config = SenderConfig(host="127.0.0.1", port_v4=1, port_v6=1, families=("v4",),
                          rate_hz=50.0)
    e = SenderEngine(session_id=1, key=KEY, streams=streams, config=config)
    assert e._streams[0].rate_hz == 25.0
