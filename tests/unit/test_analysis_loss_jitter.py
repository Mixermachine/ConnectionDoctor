"""Loss and jitter: the two numbers most likely to be quoted without their basis.

Both have a specific dishonesty to avoid. Loss: a window with no arrivals is not 100 % loss, and a
missing ledger is not a measurement. Jitter: a reordered stream inflates the RFC 3550 estimator, and
"jitter" is a different finding from "reordering".
"""

from __future__ import annotations

import pytest

from src.analysis.jitter import JitterEstimator, jitter_from_pairs
from src.analysis.loss import (
    BASIS_LEDGER,
    BASIS_RATE,
    from_ledger,
    from_rate,
    merge,
    unobserved,
)


# ---------------------------------------------------------------------------------------
# Loss: the basis is part of the answer
# ---------------------------------------------------------------------------------------

def test_no_evidence_of_sending_is_unobserved_not_one_hundred_percent() -> None:
    report = unobserved()
    assert report.observed is False
    assert report.loss_fraction is None, "an unobserved window has no fraction, not 1.0"
    assert report.effective_fraction is None
    assert report.as_dict()["loss_fraction"] is None


def test_a_ledger_makes_the_expectation_evidence() -> None:
    report = from_ledger(sent_seqs=range(1, 101), arrived_seqs=range(1, 96))
    assert report.basis == BASIS_LEDGER
    assert report.expected == 100
    assert report.received == 95
    assert report.lost == 5
    assert report.loss_fraction == pytest.approx(0.05)


def test_an_empty_ledger_is_unobserved_not_zero_loss() -> None:
    report = from_ledger(sent_seqs=[], arrived_seqs=[])
    assert report.observed is False
    assert report.loss_fraction is None


def test_a_rate_based_expectation_warns_that_a_stall_would_look_like_loss() -> None:
    report = from_rate(rate_hz=50, duration_s=10, arrived_seqs=range(1, 451))
    assert report.basis == BASIS_RATE
    assert report.expected == 500
    assert any("sender stall" in note for note in report.notes)


def test_a_planned_pause_is_removed_from_the_expectation() -> None:
    with_pause = from_rate(rate_hz=50, duration_s=10, arrived_seqs=range(1, 451),
                           skipped_interval_s=2.0)
    assert with_pause.expected == 400, "a planned pause must not inflate the expected count"
    assert any("planned pause" in note for note in with_pause.notes)


def test_duplicates_and_reordering_are_counted_separately_from_loss() -> None:
    report = from_ledger(sent_seqs=range(1, 11), arrived_seqs=[1, 2, 3, 5, 4, 6, 7, 8, 9, 10, 4])
    assert report.duplicates == 1
    assert report.reordered == 1
    assert report.lost == 0


def test_an_arrival_with_no_ledger_entry_is_flagged_not_counted() -> None:
    report = from_ledger(sent_seqs=range(1, 6), arrived_seqs=[1, 2, 3, 4, 5, 99])
    assert any("no matching ledger entry" in note for note in report.notes)


def test_effective_loss_includes_late() -> None:
    report = from_ledger(sent_seqs=range(1, 101), arrived_seqs=range(1, 96),
                         late_by_buffer={200: 3})
    assert report.late == 3
    assert report.loss_fraction == pytest.approx(0.05)
    assert report.effective_fraction == pytest.approx(0.08)


def test_merging_an_unobserved_window_poisons_the_total() -> None:
    """Skipping it would shrink the denominator: the quietest way to under-report."""
    good = from_ledger(sent_seqs=range(1, 11), arrived_seqs=range(1, 10))
    merged = merge([good, unobserved()])
    assert merged.observed is False
    assert merged.loss_fraction is None


def test_merging_keeps_the_weakest_basis() -> None:
    ledger = from_ledger(sent_seqs=range(1, 11), arrived_seqs=range(1, 11))
    rate = from_rate(rate_hz=10, duration_s=1, arrived_seqs=range(1, 11))
    assert merge([ledger, rate]).basis == BASIS_RATE


# ---------------------------------------------------------------------------------------
# Jitter
# ---------------------------------------------------------------------------------------

def test_a_steady_stream_has_near_zero_jitter() -> None:
    pairs = [(i * 20_000_000, i * 20_000_000 + 5_000_000) for i in range(50)]
    report = jitter_from_pairs(pairs)
    assert report.samples == 49
    assert report.jitter_ms == pytest.approx(0.0, abs=0.001)


def test_a_known_delay_variation_matches_the_rfc_formula() -> None:
    """One +10 ms arrival offset against a 20 ms cadence: |D| = 10 ms, so J = 10/16 = 0.625 ms."""
    pairs = [(0, 0), (20_000_000, 20_000_000), (40_000_000, 50_000_000)]
    report = jitter_from_pairs(pairs)
    assert report.max_abs_d_ns == pytest.approx(10_000_000, abs=10_000)
    assert report.jitter_ms == pytest.approx(10.0 / 16, abs=0.01)


def test_reordering_is_reported_as_contamination_not_silently_folded_in() -> None:
    pairs = [(0, 0), (20_000_000, 20_000_000), (40_000_000, 60_000_000)]
    report = jitter_from_pairs(pairs, seqs=[1, 2, 1])
    assert report.reorder_contaminated == 1
    assert any("different finding" in note for note in report.notes)


def test_no_measurable_interval_is_unobserved_not_zero() -> None:
    report = JitterEstimator().report()
    assert report.samples == 0
    assert any("unobserved, not zero" in note for note in report.notes)


def test_a_long_window_warns_about_clock_rate_drift() -> None:
    estimator = JitterEstimator()
    for i in range(3):
        estimator.add(send_ns=i * 400_000_000_000, arrival_ns=i * 400_000_000_000)
    report = estimator.report()
    assert report.window_s > 600
    assert any("clock rate drift" in note for note in report.notes)


def test_the_report_serialises_for_the_matrix_output() -> None:
    report = jitter_from_pairs([(0, 0), (20_000_000, 21_000_000)])
    payload = report.as_dict()
    for key in ("samples", "jitter_ms", "mean_abs_d_ms", "max_abs_d_ms",
                "reorder_contaminated", "window_s", "notes"):
        assert key in payload
