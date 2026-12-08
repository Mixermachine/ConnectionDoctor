"""The timeline is the artefact a human reads, so its one job is not to flatter the measurement.

A table that omits silent seconds looks continuous; a table that prints `0` for an unmeasured second
claims a measurement that never happened. Both are tested against.
"""

from __future__ import annotations

from src.analysis.timeline import build_timeline, render_timeline, summarise


def bucket(second: int, family: str = "v4", rx: int = 50, **extra) -> dict:
    return {
        "bucket_ts": 1_700_000_000 + second,
        "family": family,
        "direction": "up",
        "rx": rx,
        **extra,
    }


def test_every_second_in_the_span_is_emitted_even_when_silent() -> None:
    """Omitting silent seconds makes a broken run look continuous."""
    buckets = [bucket(0), bucket(1), bucket(4)]
    rows = build_timeline(buckets, families=["v4"])
    assert [row.offset_s for row in rows] == [0, 1, 2, 3, 4]
    assert rows[2].observed is False
    assert rows[2].received == {}, "an unmeasured second carries no count at all"


def test_an_unobserved_second_is_never_rendered_as_zero() -> None:
    rows = build_timeline([bucket(0), bucket(2)], families=["v4"])
    text = render_timeline(rows, families=["v4"])
    assert "unobserved" in text
    assert "| 1 | 0 |" not in text, "a zero would claim we measured a second in which nothing arrived"
    assert "not a second in which nothing arrived" in text


def test_a_gap_marks_the_seconds_it_spans() -> None:
    buckets = [bucket(0), bucket(1), bucket(2)]
    gap = {"start_ns": 1_700_000_000 * 10**9, "end_ns": 1_700_000_001 * 10**9,
           "duration_ms": 1000.0}
    rows = build_timeline(buckets, families=["v4"], gaps=[gap])
    assert "gap" in rows[0].flags
    assert "gap" in rows[1].flags


def test_a_stall_marks_seconds_and_excludes_them_from_short() -> None:
    """A suspended laptop produces the same server-side silence as a dead network."""
    buckets = [bucket(0, rx=0), bucket(1, rx=50)]
    rows = build_timeline(
        buckets, families=["v4"], expected_per_second={"v4": 50},
        stalls=[{"late_ms": 2000.0}],
    )
    assert "stall" in rows[0].flags
    assert rows[0].short is False, "a stalled second must not be counted as a shortfall"


def test_a_short_second_is_flagged_when_nothing_else_explains_it() -> None:
    buckets = [bucket(0, rx=10), bucket(1, rx=50), bucket(2, rx=50)]
    rows = build_timeline(buckets, families=["v4"], expected_per_second={"v4": 50})
    assert rows[0].short is True
    assert rows[1].short is False


def test_a_planned_pause_is_excluded_not_short() -> None:
    buckets = [bucket(0, rx=0), bucket(1, rx=50)]
    rows = build_timeline(
        buckets, families=["v4"], expected_per_second={"v4": 50}, pauses=[(0, 0)]
    )
    assert "excluded:pause" in rows[0].flags
    assert rows[0].short is False


def test_our_own_ring_drop_is_visible_on_the_row() -> None:
    buckets = [bucket(0, ring_dropped=3)]
    rows = build_timeline(buckets, families=["v4"])
    assert "ours:ring" in rows[0].flags


def test_both_families_are_kept_apart() -> None:
    buckets = [bucket(0, "v4", 50), bucket(0, "v6", 0), bucket(1, "v4", 50)]
    rows = build_timeline(buckets, families=["v4", "v6"])
    assert rows[0].received == {"v4": 50, "v6": 0}
    assert rows[1].received == {"v4": 50}


def test_downlink_buckets_do_not_enter_the_uplink_timeline() -> None:
    buckets = [bucket(0, "v4", 50), dict(bucket(0, "v4", 50), direction="down")]
    rows = build_timeline(buckets, families=["v4"])
    assert rows[0].received == {"v4": 50}


def test_the_summary_states_that_unobserved_is_not_clean() -> None:
    rows = build_timeline([bucket(0), bucket(3)], families=["v4"])
    summary = summarise(rows, families=["v4"])
    assert summary["seconds"] == 4
    assert summary["observed_seconds"] == 2
    assert summary["unobserved_seconds"] == 2
    assert summary["unobserved_is_not_clean"] is True


def test_the_renderer_truncates_without_hiding_that_it_did() -> None:
    rows = build_timeline([bucket(i) for i in range(10)], families=["v4"])
    text = render_timeline(rows, families=["v4"], max_rows=4)
    assert "further second(s) omitted" in text


def test_an_empty_timeline_renders_nothing_rather_than_an_empty_table() -> None:
    assert build_timeline([], families=["v4"]) == []
