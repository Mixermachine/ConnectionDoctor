"""F13: jitter and the longest silence inside a second, computed where the evidence exists.

The columns `jitter_ms`, `jitter_p50_ms`, `max_gap_ms` were in the schema and read by the dashboard,
and no code wrote them, so every real session showed `unobserved`. The counter already receives the
two timestamps needed; it simply discarded them.

Two rules these tests protect:

* a second with too little evidence reports `None`, never `0` -- one packet has no interarrival delta;
* jitter is computed from the RFC 3550 quantity D, so a constant clock offset between client and
  server cancels instead of appearing as enormous jitter.
"""

from __future__ import annotations

import pytest

from src.analysis.counters import BucketCounter, _percentile


class FakeWriter:
    def __init__(self) -> None:
        self.rows: list[tuple[str, tuple]] = []

    def submit(self, sql, params) -> bool:
        self.rows.append((sql, params))
        return True


def feed(counter: BucketCounter, samples: list[tuple[int, int]], *,
         second: int = 1_700_000_000, offset_ns: int = 500_000_000):
    """(send_ns, rx_ns) pairs, all inside one second.

    The arrivals are placed 500 ms into the second so that a negative relative offset in a test cannot
    spill into the previous bucket -- which is a property of the fixture, not of the counter.
    """
    for send_ns, rx_ns in samples:
        rx_ns += offset_ns
        counter.add(
            session_id=1, stream_id=1, family="v4", direction="up",
            rx_rt_ns=second * 1_000_000_000 + rx_ns, size=200, send_ts_ns=send_ns,
        )


def rows(writer: FakeWriter) -> list[dict]:
    out = []
    for sql, params in writer.rows:
        columns = sql.split("(", 1)[1].split(")", 1)[0].split(",")
        out.append({c.strip(): v for c, v in zip(columns, params)})
    return out


def test_a_steady_stream_has_near_zero_jitter() -> None:
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    feed(counter, [(i * 20_000_000, i * 20_000_000 + 5_000_000) for i in range(50)])
    counter.flush(before_s=1_700_000_100)

    row = rows(writer)[0]
    assert row["jitter_ms"] == 0.0, "constant spacing and constant offset is zero jitter"
    assert row["jitter_p50_ms"] == 0.0
    assert row["max_gap_ms"] == 20.0


def test_a_constant_clock_offset_does_not_become_jitter() -> None:
    """The client and server clocks are unrelated; only the change in offset matters."""
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    offset = 10**15  # a whole 11 days of offset
    feed(counter, [(i * 20_000_000 + offset, i * 20_000_000 + 5_000_000) for i in range(50)])
    counter.flush(before_s=1_700_000_100)
    assert rows(writer)[0]["jitter_ms"] == 0.0


def test_a_bursty_arrival_shows_jitter() -> None:
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    pairs = []
    for i in range(40):
        # arrivals alternate 10 ms early and late relative to a steady cadence
        jitter = 10_000_000 if i % 2 else -10_000_000
        pairs.append((i * 20_000_000, i * 20_000_000 + jitter + 5_000_000))
    feed(counter, pairs)
    counter.flush(before_s=1_700_000_100)
    row = rows(writer)[0]
    assert row["jitter_ms"] > 5.0
    assert row["jitter_p95_ms"] >= row["jitter_p50_ms"]


def test_the_longest_silence_inside_a_second_is_recorded() -> None:
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    pairs = [(i * 20_000_000, i * 20_000_000) for i in range(10)]
    pairs += [(200_000_000 + i * 20_000_000, 700_000_000 + i * 20_000_000) for i in range(10)]
    feed(counter, pairs, offset_ns=0)
    counter.flush(before_s=1_700_000_100)
    assert rows(writer)[0]["max_gap_ms"] >= 400.0


def test_a_single_packet_reports_none_not_zero() -> None:
    """One arrival has no interarrival delta, so jitter is unobserved -- not perfect."""
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    feed(counter, [(0, 0)])
    counter.flush(before_s=1_700_000_100)
    row = rows(writer)[0]
    assert row["jitter_ms"] is None
    assert row["jitter_p50_ms"] is None
    assert row["max_gap_ms"] is None
    assert row["rx"] == 1


def test_the_sample_list_is_bounded() -> None:
    """A flood must not turn a per-second counter into a memory leak."""
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    # 0.15 ms apart: 2500 samples still land inside one second, which 1 ms spacing cannot do.
    feed(counter, [(i * 150_000, i * 150_000) for i in range(2500)])
    bucket = next(iter(counter._buckets.values()))
    assert len(bucket.d_values) <= 2048
    assert bucket.jitter_truncated is True


@pytest.mark.parametrize("fraction,expected", [(0.0, 1.0), (0.5, 3.0), (1.0, 5.0)])
def test_percentiles_are_nearest_rank(fraction, expected) -> None:
    assert _percentile([1_000_000, 3_000_000, 5_000_000], fraction) == expected


def test_an_empty_sample_list_has_no_percentile() -> None:
    assert _percentile([], 0.5) is None


def test_a_silence_spanning_a_second_boundary_is_still_reported() -> None:
    """Resetting the delta at the boundary made a 1 s silence invisible in every bucket.

    It is attributed to the second the silence ended in, which is where an operator would look.
    """
    writer = FakeWriter()
    counter = BucketCounter(writer=writer)
    # Two arrivals in second N, then a 1 s silence, then arrivals in second N+1.
    counter.add(session_id=1, stream_id=1, family="v4", direction="up",
                rx_rt_ns=1_700_000_000_900_000_000, size=200, send_ts_ns=0)
    counter.add(session_id=1, stream_id=1, family="v4", direction="up",
                rx_rt_ns=1_700_000_001_900_000_000, size=200, send_ts_ns=0)
    counter.flush(before_s=1_700_000_100)

    buckets = {row["bucket_ts"]: row for row in rows(writer)}
    later = buckets[1_700_000_001]
    assert later["max_gap_ms"] >= 900.0, "the silence ended in this second, so it is reported here"
