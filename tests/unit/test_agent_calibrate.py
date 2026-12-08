"""The timing floor is measured, not quoted.

Every "small" number in a verdict is bounded by this: a 20 ms jitter figure is meaningless on a clock
that resolves to 15 ms, and a claimed inversion may be timer granularity. The plan requires the floor
per OS, embedded in the verdict, so these fixtures pin the arithmetic and the wording.
"""

from __future__ import annotations

import pytest

from client.connectiondoctor_agent.calibrate import (
    TimerFloor,
    calibrate,
    measure_resolution,
    measure_roundtrip,
)


def test_resolution_is_the_smallest_non_zero_delta() -> None:
    ticks = iter([0, 100, 300, 400, 1000, 1100])
    assert measure_resolution(samples=5, reader=lambda: next(ticks)) == 100


def test_resolution_ignores_zero_deltas() -> None:
    """A timer that returns the same value twice must not report a floor of zero."""
    ticks = iter([5, 5, 5, 25, 50])
    assert measure_resolution(samples=4, reader=lambda: next(ticks)) == 20


def test_a_missing_round_trip_is_unmeasured_not_zero(monkeypatch) -> None:
    """Built through the real code path, not a hand-made object: 0 ns must never read as "fast"."""
    import client.connectiondoctor_agent.calibrate as mod

    monkeypatch.setattr(mod, "measure_roundtrip", lambda samples=200: [])
    floor = mod.calibrate(resolution_samples=10, roundtrip_samples=10)
    assert floor.sub_millisecond is False, "0 ns is not a measurement of a fast machine"
    assert any("unmeasured" in note for note in floor.notes)


def test_a_coarse_timer_produces_a_warning_not_a_claim() -> None:
    floor = TimerFloor(resolution_ns=15_000_000, roundtrip_p50_ns=2_000_000, roundtrip_min_ns=1,
                       samples=10, platform="test",
                       notes=["the timer resolves only to milliseconds"])
    assert floor.sub_millisecond is False
    assert floor.as_dict()["sub_millisecond"] is False


def test_the_summary_line_states_what_the_numbers_rest_on() -> None:
    floor = TimerFloor(resolution_ns=100, roundtrip_p50_ns=350_000, roundtrip_min_ns=200_000,
                       samples=50, platform="win32/AMD64", notes=[])
    line = floor.summary_line()
    assert "100 ns resolution" in line
    assert "350 us" in line
    assert "win32/AMD64" in line
    line.encode("ascii")


def test_calibrate_returns_a_measurable_floor_on_this_machine() -> None:
    floor = calibrate(resolution_samples=200, roundtrip_samples=20)
    assert floor.resolution_ns > 0, "a timer with no resolution is a broken measurement"
    assert floor.samples >= 0
    assert floor.platform
    if floor.samples:
        assert floor.roundtrip_min_ns <= floor.roundtrip_p50_ns


def test_roundtrip_measurement_actually_measures() -> None:
    trips = measure_roundtrip(samples=10)
    assert trips, "loopback UDP must complete on any platform this runs on"
    assert all(trip >= 0 for trip in trips)
