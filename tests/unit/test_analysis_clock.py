"""Fixtures for the clock classifier.

The three jumps are indistinguishable in a naive timeline, and each has been misreported as network
loss by real tools. Each fixture asserts both what the classifier says **and what it must not say**:
an NTP step must never be a process stall, and a suspend must never be an NTP step.
"""

from __future__ import annotations

import pytest

from src.analysis.clock import ClockTracker

S = 1_000_000_000  # 1 second in ns


def tracker() -> ClockTracker:
    return ClockTracker()


# ---------------------------------------------------------------------------------------
# The three jumps
# ---------------------------------------------------------------------------------------

def test_steady_sampling_is_stable() -> None:
    clock = tracker()
    for i in range(10):
        clock.add(mono_ns=i * S, real_ns=1_700_000_000 * S + i * S)
    assessment = clock.assess()
    assert assessment.regime == "stable"
    assert assessment.usable is True
    assert assessment.events == []


def test_a_suspend_is_realtime_advancing_without_monotonic() -> None:
    """Linux CLOCK_MONOTONIC excludes suspend time; CLOCK_REALTIME includes it."""
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    clock.add(mono_ns=S, real_ns=1_700_000_001 * S)
    # Machine slept for 2 s: realtime moved 2 s, monotonic barely moved.
    event = clock.add(mono_ns=S + 10_000_000, real_ns=1_700_000_003 * S)

    assert event is not None
    assert event.kind == "suspend"
    assert event.ours is True
    assert clock.assess().regime == "suspend"


def test_a_deschedule_is_both_clocks_advancing_together() -> None:
    """The process was starved. Nothing about the network changed."""
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    event = clock.add(mono_ns=2 * S, real_ns=1_700_000_002 * S)

    assert event is not None
    assert event.kind == "process_stall"
    assert event.ours is True
    assert clock.assess().regime == "process_stall"


def test_an_ntp_step_is_not_a_process_stall() -> None:
    """The wall clock was corrected. The network was fine, and the window is unusable for latency."""
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    clock.add(mono_ns=S, real_ns=1_700_000_001 * S)
    # +2 s wall-clock correction with monotonic advancing normally.
    event = clock.add(mono_ns=2 * S, real_ns=1_700_000_005 * S)

    assert event is not None
    assert event.kind == "ntp_step", "a wall-clock step must not be reported as our deschedule"
    assert event.ours is False
    assessment = clock.assess()
    assert assessment.regime == "clock_unstable"
    assert assessment.usable is False, "latency across an NTP step cannot be computed"
    assert any("not evidence" in note for note in assessment.notes)


def test_a_backward_ntp_step_is_detected_too() -> None:
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    event = clock.add(mono_ns=S, real_ns=1_699_999_998 * S)
    assert event is not None
    assert event.kind == "ntp_step"


# ---------------------------------------------------------------------------------------
# Precision, stated rather than assumed
# ---------------------------------------------------------------------------------------

def test_coarse_sampling_reports_its_own_uncertainty() -> None:
    """1 Hz pairs cannot support a 100 ms latency claim, and the assessment must say so."""
    clock = tracker()
    for i in range(5):
        clock.add(mono_ns=i * S, real_ns=1_700_000_000 * S + i * S,
                  server_rt_ns=1_700_000_000 * S + i * S)
    assessment = clock.assess()
    assert assessment.uncertainty_ns == pytest.approx(S / 2, rel=0.01)
    assert assessment.offset_ns == 0


def test_fine_sampling_produces_no_coarse_warning() -> None:
    clock = tracker()
    for i in range(20):
        clock.add(mono_ns=i * 20_000_000, real_ns=1_700_000_000 * S + i * 20_000_000,
                  server_rt_ns=1_700_000_000 * S + i * 20_000_000 + 5_000_000)
    assessment = clock.assess()
    assert assessment.uncertainty_ns < 250_000_000
    assert not any("too coarse" in note for note in assessment.notes)


def test_an_offset_is_estimated_from_server_samples() -> None:
    clock = tracker()
    for i in range(5):
        clock.add(
            mono_ns=i * S,
            real_ns=1_700_000_000 * S + i * S,
            server_rt_ns=1_700_000_000 * S + i * S + 40_000_000,  # server 40 ms ahead
        )
    assert clock.assess().offset_ns == 40_000_000


# ---------------------------------------------------------------------------------------
# Per-packet uncertainty
# ---------------------------------------------------------------------------------------

def test_a_timestamp_far_from_any_sample_is_uncertain() -> None:
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    clock.add(mono_ns=S, real_ns=1_700_000_001 * S)
    assert clock.is_uncertain(mono_ns=S + 100_000_000) is False
    assert clock.is_uncertain(mono_ns=100 * S) is True, "30 s from the nearest sample"


def test_a_timestamp_near_an_ntp_step_is_uncertain() -> None:
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    clock.add(mono_ns=S, real_ns=1_700_000_001 * S)
    clock.add(mono_ns=2 * S, real_ns=1_700_000_005 * S)  # step at 2 s
    assert clock.is_uncertain(mono_ns=2 * S + 100_000_000) is True


def test_no_samples_means_uncertain_not_trusted() -> None:
    assert ClockTracker().is_uncertain(mono_ns=1) is True


# ---------------------------------------------------------------------------------------
# Insufficient evidence
# ---------------------------------------------------------------------------------------

def test_one_sample_is_insufficient_and_says_so() -> None:
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    assessment = clock.assess()
    assert assessment.regime == "insufficient"
    assert assessment.usable is False
    assert any("nothing can be said" in note for note in assessment.notes)


def test_the_assessment_serialises_for_the_report() -> None:
    clock = tracker()
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    clock.add(mono_ns=S, real_ns=1_700_000_001 * S)
    payload = clock.assess().as_dict()
    for key in ("regime", "usable", "offset_ns", "uncertainty_ns", "samples", "events", "notes"):
        assert key in payload


def test_the_sampling_cadence_is_not_mistaken_for_a_deschedule() -> None:
    """The first version reported a perfectly steady 1 Hz clock as `process_stall`.

    The sampling interval looked like a 1 s scheduling delay, because the classifier had no idea how
    often it was sampling. This is the regression test for that.
    """
    clock = ClockTracker(expected_interval_ns=S)
    for i in range(6):
        clock.add(mono_ns=i * S, real_ns=1_700_000_000 * S + i * S)
    assessment = clock.assess()
    assert assessment.regime == "stable"
    assert assessment.events == []


def test_a_real_deschedule_is_still_caught_at_one_hertz_sampling() -> None:
    """Correctness in the other direction: the fix must not make the classifier blind."""
    clock = ClockTracker(expected_interval_ns=S)
    clock.add(mono_ns=0, real_ns=1_700_000_000 * S)
    event = clock.add(mono_ns=3 * S, real_ns=1_700_000_003 * S)  # 3 s for a 1 s cadence
    assert event is not None
    assert event.kind == "process_stall"
