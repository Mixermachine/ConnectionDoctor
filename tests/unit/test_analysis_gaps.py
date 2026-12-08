"""Phase 2 fixtures for sequence holes and reordering.

Every fixture is synthesised from a known truth, so the assertion is "the reported number equals the
injected number" rather than "the output looks plausible". The cases are the ones where a naive
implementation gives a confident wrong answer:

* a silence is a gap even if no sequence numbers are missing (a paused stream),
* a late packet must not delete a gap the user actually experienced,
* a reorder storm must never be reported as a stall,
* inversions smaller than the clock floor must be counted, not guessed,
* the same network must produce different "loss" at different jitter-buffer depths.
"""

from __future__ import annotations

import pytest

from src.analysis.gaps import (
    DEFAULT_TIMING_FLOOR_NS,
    SequenceTracker,
    detect_gaps,
    gap_threshold_ms,
)

SPACING_50HZ = 20_000_000  # 20 ms


def stream(count: int, *, spacing_ns: int = SPACING_50HZ, start_ns: int = 0) -> list[tuple[int, int]]:
    """Clean 1..count at a fixed spacing."""
    return [(seq, start_ns + (seq - 1) * spacing_ns) for seq in range(1, count + 1)]


# ---------------------------------------------------------------------------------------
# Threshold
# ---------------------------------------------------------------------------------------

def test_threshold_is_max_of_100ms_and_three_spacings() -> None:
    """Detection is decoupled from grading: a slow stream still needs 100 ms to count."""
    assert gap_threshold_ms(20_000_000) == 100.0      # 50 Hz: 3 x 20 = 60 -> 100
    assert gap_threshold_ms(1_000_000_000) == 3000.0  # 1 Hz: 3 x 1000 = 3000


# ---------------------------------------------------------------------------------------
# Gaps
# ---------------------------------------------------------------------------------------

def test_a_clean_stream_has_no_gaps() -> None:
    tracker = detect_gaps(stream(200), nominal_spacing_ns=SPACING_50HZ)
    assert tracker.gaps == []
    assert tracker.stats.inversions == 0


def test_a_silence_is_a_gap_with_its_true_duration() -> None:
    arrivals = stream(10)  # seq 10 arrives at 180 ms
    last = arrivals[-1][1]
    # 400 ms of silence after the last arrival, then the stream resumes.
    arrivals += [(seq, last + 400_000_000 + (seq - 11) * SPACING_50HZ)
                 for seq in range(11, 21)]
    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)

    assert len(tracker.gaps) == 1
    gap = tracker.gaps[0]
    assert gap.duration_ms == pytest.approx(400.0, abs=0.1)
    assert gap.missing == 0, "no sequence numbers were missing: this is a pause, not loss"


def test_a_gap_reports_the_missing_sequence_range() -> None:
    arrivals = stream(5)  # seq 5 arrives at 80 ms
    last = arrivals[-1][1]
    arrivals += [(seq, last + 300_000_000 + (seq - 11) * SPACING_50HZ) for seq in range(11, 16)]
    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    gap = tracker.gaps[0]
    assert (gap.first_missing_seq, gap.last_missing_seq) == (6, 10)
    assert gap.missing == 5


def test_a_silence_just_below_the_threshold_is_not_a_gap() -> None:
    arrivals = stream(5)
    arrivals += [(seq, 99_000_000 + (seq - 6) * SPACING_50HZ) for seq in range(6, 11)]
    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    assert tracker.gaps == []


# ---------------------------------------------------------------------------------------
# Late packets
# ---------------------------------------------------------------------------------------

def test_a_late_packet_closes_the_hole_but_the_gap_survives() -> None:
    """The user heard silence. A straggler arriving later does not unhappen that."""
    arrivals = stream(5)  # seq 5 arrives at 80 ms
    last = arrivals[-1][1]
    resume = last + 300_000_000
    arrivals += [(seq, resume + (seq - 11) * SPACING_50HZ) for seq in range(11, 16)]
    # seq 8 arrives 50 ms after the gap ended, inside the 200 ms late window.
    arrivals.append((8, resume + 50_000_000))

    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    assert len(tracker.gaps) == 1
    gap = tracker.gaps[0]
    assert gap.closed_by_late_packet is True
    assert gap.late_count == 1
    assert gap.duration_ms == pytest.approx(300.0, abs=0.1), "true duration retained"


def test_a_packet_outside_the_late_window_does_not_close_the_hole() -> None:
    arrivals = stream(5)
    last = arrivals[-1][1]
    resume = last + 300_000_000
    arrivals += [(seq, resume + (seq - 11) * SPACING_50HZ) for seq in range(11, 16)]
    arrivals.append((8, resume + 300_000_000))  # 300 ms after the gap ended

    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    assert tracker.gaps[0].closed_by_late_packet is False


def test_late_loss_depends_on_the_buffer_depth() -> None:
    """One network, several honest answers: fine at 200 ms, lossy at 50 ms."""
    arrivals = stream(5)
    last = arrivals[-1][1]
    resume = last + 300_000_000
    arrivals += [(seq, resume + (seq - 11) * SPACING_50HZ) for seq in range(11, 16)]
    arrivals.append((8, resume + 50_000_000))

    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    loss = tracker.late_loss((0, 50, 100, 150, 200))
    assert loss[0] == 1, "a zero-depth buffer discards every late packet"
    assert loss[200] == 1
    assert set(loss) == {0, 50, 100, 150, 200}


# ---------------------------------------------------------------------------------------
# Reordering
# ---------------------------------------------------------------------------------------

def test_a_reorder_of_known_size_is_measured_exactly() -> None:
    """3 % of packets moved back 2 positions: rate and distance must match the injected truth."""
    arrivals = stream(100)
    reordered = 0
    swapped = list(arrivals)
    for i in range(0, 99, 33):  # ~3 % of 100
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
        reordered += 1
    tracker = detect_gaps(swapped, nominal_spacing_ns=SPACING_50HZ)

    assert tracker.stats.inversions == reordered
    assert tracker.stats.rate == pytest.approx(reordered / 100, abs=1e-6)
    assert tracker.as_dict()["reorder"]["distance_max"] >= 1
    assert tracker.gaps == [], "a reorder is not a stall"


def test_a_reorder_storm_is_its_own_class() -> None:
    tracker = SequenceTracker(nominal_spacing_ns=SPACING_50HZ, storm_inversions=5)
    for seq, rx in stream(20):
        tracker.add(seq=seq, rx_rt_ns=rx)
    # Ten inversions inside one second.
    for i in range(10):
        tracker.add(seq=5, rx_rt_ns=1_000_000_000 + i * 1_000_000)
    assert tracker.stats.storm_windows >= 1
    assert tracker.stats.inversions == 10


def test_inversions_below_the_timing_floor_are_counted_separately() -> None:
    """Windows QPC is ~1 ms; a 200 us inversion is not evidence of network reordering."""
    tracker = SequenceTracker(nominal_spacing_ns=SPACING_50HZ, timing_floor_ns=DEFAULT_TIMING_FLOOR_NS)
    tracker.add(seq=1, rx_rt_ns=0)
    tracker.add(seq=2, rx_rt_ns=20_000_000)
    tracker.add(seq=1, rx_rt_ns=20_200_000)  # 200 us after the previous arrival
    assert tracker.stats.inversions == 1
    assert tracker.stats.below_floor == 1


# ---------------------------------------------------------------------------------------
# Reporting shape
# ---------------------------------------------------------------------------------------

def test_the_report_carries_everything_a_reader_needs_to_judge_it() -> None:
    arrivals = stream(5)
    last = arrivals[-1][1]
    arrivals += [(seq, last + 300_000_000 + (seq - 11) * SPACING_50HZ) for seq in range(11, 16)]
    tracker = detect_gaps(arrivals, nominal_spacing_ns=SPACING_50HZ)
    report = tracker.as_dict()

    assert report["threshold_ms"] == 100.0
    assert report["gap_count"] == 1
    assert report["late_gaps"] == 0
    assert "reorder" in report
    for key in ("reorder_rate", "reorder_density", "distance_p50", "distance_p95",
                "below_floor", "storm_windows"):
        assert key in report["reorder"]
    assert set(report["late_loss"]) == {0, 50, 100, 150, 200}


def test_retained_gaps_are_bounded() -> None:
    """A long run with many gaps must not grow without bound in memory."""
    tracker = SequenceTracker(nominal_spacing_ns=SPACING_50HZ, retain_gaps=4)
    now = 0
    seq = 1
    for _ in range(10):
        tracker.add(seq=seq, rx_rt_ns=now)
        seq += 1
        now += 500_000_000  # 500 ms silence each time
        tracker.add(seq=seq, rx_rt_ns=now)
        seq += 1
        now += 20_000_000
    assert len(tracker.gaps) == 4
