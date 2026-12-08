"""Phase 6: the document an ISP ticket attaches.

An ISP cannot act on "the internet keeps dropping". It can act on a document that names the seconds,
the direction, the family, and the duration — and that says what it did **not** measure.

So the tests are about the promises the document makes:

* a second that was not measured is written as `unobserved`, never `0`;
* a granted mode that never ran appears under "what this run does not cover";
* a gap row from `gap_events` (seconds) actually lands on the right row in the table (nanoseconds);
* nothing attributes a cause the analyser did not record.
"""

from __future__ import annotations

import pytest

from src.export.stall_timeline import render_csv, render_stall_timeline


def bucket(ts: int, rx: int, *, family="v4", stream_id=1, **extra) -> dict:
    row = {
        "bucket_ts": ts, "stream_id": stream_id, "family": family, "direction": "up", "rx": rx,
    }
    row.update(extra)
    return row


SESSION = {
    "session_id": 4242,
    "device_label": "laptop",
    "modes": '["audio", "video"]',
    "state": "stopped",
    "created_at": 1_700_000_000.0,
    "closed_at": 1_700_000_010.0,
    "grant_id": "g-abc",
}


def test_the_document_names_the_session_and_the_build() -> None:
    doc = render_stall_timeline(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50)],
        gaps=[],
    )
    assert "# ConnectionDoctor stall timeline" in doc
    assert "4242" in doc
    assert "laptop" in doc
    assert "g-abc" in doc


def test_an_unmeasured_second_is_the_word_not_a_zero() -> None:
    """The table omitting silent seconds would look like a continuous clean measurement."""
    doc = render_stall_timeline(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50), bucket(1_700_000_003, 50)],
        gaps=[],
    )
    assert "unobserved" in doc
    assert "seconds NOT measured | 2" in doc
    assert "It is **not** a second in which nothing arrived" in doc


def test_a_gap_row_in_seconds_lands_on_the_right_row() -> None:
    """`gap_events` stores seconds; the overlay wants nanoseconds.

    Before this conversion the table said `gap: 0` while the gap list above it had entries in it.
    """
    gaps = [{
        "start_ts": 1_700_000_001.0, "end_ts": 1_700_000_001.9, "duration_ms": 900.0,
        "missing": 45, "family": "v4", "stream_id": 1, "axis_a": "unattributed",
    }]
    doc = render_stall_timeline(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50), bucket(1_700_000_001, 5), bucket(1_700_000_002, 50)],
        gaps=gaps,
    )
    assert "seconds flagged gap | 1" in doc
    assert "| 1 | 5 | gap |" in doc


def test_a_mode_that_did_not_run_is_declared_not_omitted() -> None:
    """A report that silently omits video looks like a report that cleared video."""
    doc = render_stall_timeline(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50)],
        gaps=[],
        cards={"modes_not_measured": [
            {"mode": "video", "reason": "granted, but no stream was opened"}
        ]},
    )
    assert "## What this run does not cover" in doc
    assert "| video | granted, but no stream was opened |" in doc
    assert "Its absence is not evidence that it was healthy." in doc


def test_no_gap_rows_says_so_rather_than_claiming_a_clean_run() -> None:
    doc = render_stall_timeline(
        session=SESSION, buckets=[bucket(1_700_000_000, 50)], gaps=[]
    )
    assert "No gap rows were recorded for this session" in doc
    assert "no silences occurred" in doc, "the distinction must be spelled out"


def test_expected_per_second_marks_short_seconds() -> None:
    doc = render_stall_timeline(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50), bucket(1_700_000_001, 10)],
        gaps=[],
        expected_per_second={"v4": 50},
    )
    assert "seconds short of expected | 1" in doc


def test_attribution_is_not_invented() -> None:
    """The document may repeat what the analyser recorded, and nothing more."""
    gaps = [{
        "start_ts": 1_700_000_001.0, "end_ts": 1_700_000_001.2, "duration_ms": 200.0,
        "missing": 10, "family": "v4", "stream_id": 1, "axis_a": "unattributed",
    }]
    doc = render_stall_timeline(
        session=SESSION, buckets=[bucket(1_700_000_001, 40)], gaps=gaps
    )
    assert "unattributed" in doc
    for verdict in ("packet loss", "congestion", "ISP fault", "line fault"):
        assert verdict not in doc.lower()


def test_the_document_is_deterministic() -> None:
    """Same evidence, same bytes: two exports of one session can be diffed."""
    args = dict(
        session=SESSION,
        buckets=[bucket(1_700_000_000, 50), bucket(1_700_000_002, 40)],
        gaps=[{"start_ts": 1_700_000_001.0, "end_ts": 1_700_000_001.5,
               "duration_ms": 500.0, "missing": 25, "family": "v4", "stream_id": 1,
               "axis_a": "unattributed"}],
    )
    assert render_stall_timeline(**args) == render_stall_timeline(**args)


def test_csv_has_a_fixed_column_order_and_empty_cells() -> None:
    text = render_csv([bucket(1_700_000_000, 50, jitter_ms=None, max_gap_ms=None)])
    header, row = text.strip().splitlines()
    assert header.startswith("bucket_ts,stream_id,family,direction,rx")
    assert ",," in row, "a missing value is an empty cell, not 0"
    assert "None" not in row


def test_csv_and_markdown_agree_on_the_count() -> None:
    buckets = [bucket(1_700_000_000, 50), bucket(1_700_000_001, 0), bucket(1_700_000_002, 30)]
    csv_lines = render_csv(buckets).strip().splitlines()
    assert len(csv_lines) == 1 + len(buckets)
    doc = render_stall_timeline(session=SESSION, buckets=buckets, gaps=[])
    assert "seconds in span | 3" in doc


@pytest.mark.parametrize("modes", ['["audio"]', "audio", None, 7])
def test_a_malformed_modes_column_does_not_break_the_document(modes) -> None:
    doc = render_stall_timeline(
        session=dict(SESSION, modes=modes), buckets=[bucket(1_700_000_000, 50)], gaps=[]
    )
    assert "# ConnectionDoctor stall timeline" in doc


def test_a_granted_but_unused_stream_does_not_invent_a_shortfall() -> None:
    """The live document reported "9 seconds short of expected" on a run that behaved as configured.

    Audio was granted at 50 Hz and sent 50 Hz; video was granted and never opened. Summing both
    rates set the target at 230/s, so every second looked short -- a fabricated fault, produced by the
    document meant to report real ones. Only streams that carried traffic may set an expectation.
    """
    from src.api.routes_sessions import _expected_per_second

    streams = [
        {"stream_id": 1, "rate_hz": 50.0, "families": ["v4"]},   # audio, sending
        {"stream_id": 3, "rate_hz": 180.0, "families": ["v4"]},  # video, never sent
    ]
    buckets = [
        {"stream_id": 1, "family": "v4", "rx": 50, "bucket_ts": 1},
        {"stream_id": 3, "family": "v4", "rx": 0, "bucket_ts": 1},
    ]
    assert _expected_per_second(streams, buckets) == {"v4": 50}


def test_no_traffic_at_all_means_no_expectation() -> None:
    """With nothing received, there is no basis for calling any second short."""
    from src.api.routes_sessions import _expected_per_second

    streams = [{"stream_id": 1, "rate_hz": 50.0, "families": ["v4"]}]
    buckets = [{"stream_id": 1, "family": "v4", "rx": 0, "bucket_ts": 1}]
    assert _expected_per_second(streams, buckets) == {}
