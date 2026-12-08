"""Phase 5b: a mode that was off must never render as a measured zero.

The gate says "dashboard renders a live local session with per-mode cards and `not measured` for off
modes". These tests are about the data, not the pixels, because a dashboard that paints
`0 packets, 0 gaps` for a mode that never ran is the exact failure the brief's §5 warns about: the
absence of evidence rendered as evidence of health.
"""

from __future__ import annotations

import pytest

from src.analysis.dashboard import (
    MARKER_HOLD,
    MARKER_INSTRUMENT,
    build_mode_cards,
)

SESSION = {"session_id": 7, "modes": '["audio", "video"]', "state": "stopped"}


def stream(stream_id: int, mode: str, families=("v4", "v6")) -> dict:
    return {
        "stream_id": stream_id,
        "mode_name": mode,
        "families": list(families),
        "echo_policy": "all",
        "rate_hz": 50.0,
    }


def bucket(stream_id: int, family: str, *, rx=50, expected=50, **extra) -> dict:
    row = {
        "stream_id": stream_id,
        "family": family,
        "direction": "up",
        "rx": rx,
        "expected": expected,
        "jitter_p50_ms": 1.5,
        "max_gap_ms": 20.0,
        "echo_sent": rx,
        "echo_coverage_pct": 100.0,
        "ring_dropped": 0,
        "rxq_dropped": 0,
        "server_hold_high": 0,
    }
    row.update(extra)
    return row


def test_a_granted_mode_with_no_stream_is_not_measured_not_zero() -> None:
    """The whole point. `video` was granted and never opened a stream."""
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4"), bucket(1, "v6")],
        gaps=[],
    )
    video = next(c for c in cards["cards"] if c["mode"] == "video")
    assert video["measured"] is False
    assert video["not_measured_reason"] == "granted, but no stream was opened"
    assert video["families"] == {}, "no family rows at all, rather than zeros"
    assert video["echo"] is None
    assert cards["modes_measured"] == ["audio"]
    assert cards["modes_not_measured"] == [
        {"mode": "video", "reason": "granted, but no stream was opened"}
    ]


def test_a_stream_that_recorded_nothing_is_not_measured() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio"), stream(2, "video")],
        buckets=[bucket(1, "v4"), bucket(1, "v6")],
        gaps=[],
    )
    video = next(c for c in cards["cards"] if c["mode"] == "video")
    assert video["measured"] is False
    assert video["not_measured_reason"] == "stream opened, nothing was recorded"


def test_a_stream_that_recorded_rows_but_nothing_arrived_is_not_measured() -> None:
    """Rows exist; every one of them is zero. That is an observation of silence, not of health."""
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(2, "video")],
        buckets=[bucket(2, "v4", rx=0, expected=50), bucket(2, "v6", rx=0, expected=50)],
        gaps=[],
    )
    video = next(c for c in cards["cards"] if c["mode"] == "video")
    assert video["measured"] is False
    assert video["not_measured_reason"] == "stream opened, nothing arrived"
    assert video["families"]["v4"]["rx"] == 0, "the observation is still reported honestly"


def test_a_mode_that_was_never_granted_but_has_a_stream_is_flagged() -> None:
    """A stream for an ungranted mode means the grant and the measurement disagree."""
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio"), stream(9, "soak")],
        buckets=[bucket(1, "v4"), bucket(9, "v4")],
        gaps=[],
    )
    soak = next(c for c in cards["cards"] if c["mode"] == "soak")
    assert soak["granted"] is False
    assert "not granted" in soak["not_measured_reason"]


def test_a_measured_mode_reports_per_family_numbers() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[
            bucket(1, "v4", rx=50, expected=50),
            bucket(1, "v6", rx=40, expected=50, jitter_p50_ms=3.0, max_gap_ms=120.0),
        ],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert audio["measured"] is True
    assert audio["not_measured_reason"] is None
    assert audio["families"]["v4"]["rx"] == 50
    assert audio["families"]["v6"]["not_arrived"] == 10
    assert audio["families"]["v6"]["max_gap_ms"] == 120.0


def test_a_family_with_no_rows_reports_none_not_zero() -> None:
    """`None` and `0` are different answers; the UI renders `unobserved` for the former."""
    cards = build_mode_cards(
        session={"session_id": 7, "modes": '["audio"]', "state": "stopped"},
        streams=[stream(1, "audio", families=("v4", "v6"))],
        buckets=[bucket(1, "v4")],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert audio["families"]["v6"]["rx"] is None
    assert audio["families"]["v6"]["jitter_p50_ms"] is None


def test_instrument_drops_mark_the_card_rather_than_the_path() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4", ring_dropped=3)],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert MARKER_INSTRUMENT in audio["markers"]


def test_a_high_server_hold_is_marked() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4", server_hold_high=1)],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert MARKER_HOLD in audio["markers"]


def test_suppressed_echoes_make_the_downlink_unobservable_on_the_card() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4", echo_throttled=5)],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert audio["echo"]["downlink_observable"] is False
    assert audio["echo"]["throttled"] == 5


def test_an_active_session_is_marked_provisional() -> None:
    cards = build_mode_cards(
        session={"session_id": 7, "modes": '["audio"]', "state": "active"},
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4")],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert "PROVISIONAL" in audio["markers"]


def test_gaps_are_counted_per_mode_and_by_attribution() -> None:
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio"), stream(2, "video")],
        buckets=[bucket(1, "v4"), bucket(2, "v4")],
        gaps=[
            {"stream_id": 1, "attribution": "path"},
            {"stream_id": 1, "attribution": "path"},
            {"stream_id": 2, "attribution": "client-send-stall"},
        ],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    video = next(c for c in cards["cards"] if c["mode"] == "video")
    assert audio["gaps"]["count"] == 2
    assert audio["gaps"]["reason"] is None
    assert audio["gaps"]["attributed"] == {"path": 2}
    assert video["gaps"]["count"] == 1


@pytest.mark.parametrize("modes", ["audio", None, "", "[not json", 42])
def test_a_malformed_modes_column_does_not_crash_the_page(modes) -> None:
    """A stored row can be older than the current format; the dashboard must still render.

    It renders *nothing* rather than guessing: an unparseable modes column is not evidence that any
    mode ran, and inventing one would put a card on the page for a measurement that may not exist.
    """
    cards = build_mode_cards(
        session={"session_id": 7, "modes": modes, "state": "stopped"},
        streams=[],
        buckets=[],
        gaps=[],
    )
    assert cards["cards"] == []
    assert cards["modes_measured"] == []
    assert cards["modes_granted"] == []


def test_a_valid_modes_column_still_parses() -> None:
    """The guard must not be so defensive that it stops reading real rows."""
    cards = build_mode_cards(
        session={"session_id": 7, "modes": '["audio", "video"]', "state": "stopped"},
        streams=[], buckets=[], gaps=[],
    )
    assert cards["modes_granted"] == ["audio", "video"]
    assert [c["mode"] for c in cards["cards"]] == ["audio", "video"]


def test_zero_gaps_is_not_claimed_when_no_gap_rows_exist() -> None:
    """Nothing writes `gap_events` yet, so an empty table is not evidence of a clean run.

    Reporting `0 gaps` for a session whose gap recorder never ran is the overstatement the brief
    forbids: it turns an unmeasured thing into a reassuring number.
    """
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio")],
        buckets=[bucket(1, "v4")],
        gaps=[],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert audio["measured"] is True
    assert audio["gaps"]["count"] is None, "not observed, so not zero"
    assert "not observed" in audio["gaps"]["reason"]


def test_zero_gaps_is_stated_once_the_recorder_is_proven_active() -> None:
    """A row for another stream proves the recorder ran, so a per-mode zero becomes a real answer."""
    cards = build_mode_cards(
        session=SESSION,
        streams=[stream(1, "audio"), stream(2, "video")],
        buckets=[bucket(1, "v4"), bucket(2, "v4")],
        gaps=[{"stream_id": 2, "attribution": "path"}],
    )
    audio = next(c for c in cards["cards"] if c["mode"] == "audio")
    assert audio["gaps"]["count"] == 0
    assert audio["gaps"]["reason"] is None
