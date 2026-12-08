"""Fixtures for the attribution ladder.

Each case is one of the ways this project could give a confident wrong answer. The assertions check
both what the ladder says and what it must refuse to say: an axis that was not reachable must be
`n/a`, and no verdict may use a word for something that was not measured.
"""

from __future__ import annotations

import pytest

from src.analysis.attribution import (
    AXIS_A,
    AXIS_B,
    AXIS_C,
    DIRECTION,
    Integrity,
    LedgerEvidence,
    MachineEvidence,
    PathEvidence,
    PauseWindow,
    Verdict,
    attribute,
)

GAP = {"gap_start_ns": 1_000_000_000, "gap_end_ns": 1_400_000_000}


def verdict(**kwargs) -> Verdict:
    return attribute(**GAP, **kwargs)


# ---------------------------------------------------------------------------------------
# Axis 0: integrity vetoes everything
# ---------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "integrity, needle",
    [
        (Integrity(rxq_dropped_delta=3), "kernel dropped"),
        (Integrity(ring_dropped=2), "our own ring"),
        (Integrity(echo_tx_dropped=1), "downlink queue"),
        (Integrity(server_hold_high=True), "held packets"),
        (Integrity(clock_regime="clock_unstable"), "wall clock stepped"),
        (Integrity(pod_restart=True), "restarted"),
    ],
)
def test_any_instrument_fault_vetoes_the_network_axes(integrity, needle) -> None:
    result = verdict(
        integrity=integrity,
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=False),
    )
    assert result.axis_a == "instrument-uncertain"
    assert result.axis_b == "n/a", "a partial answer invites the wrong inference"
    assert result.axis_c == "n/a"
    assert result.answers_the_network is False
    assert any(needle in note for note in result.notes)


def test_a_clean_instrument_does_not_veto() -> None:
    assert Integrity().vetoes() is None


# ---------------------------------------------------------------------------------------
# Axis A: who was silent
# ---------------------------------------------------------------------------------------

def test_a_planned_pause_is_excluded_not_reported_as_a_stall() -> None:
    result = verdict(
        pause=PauseWindow(start_ns=900_000_000, end_ns=1_500_000_000, resume_ms=120.0),
    )
    assert result.axis_a == "excluded:scheduled-pause"
    assert result.answers_the_network is False


def test_a_pause_that_does_not_resume_is_graded_as_a_gap() -> None:
    """T3 exists because a failed resume used to vanish into the exclusion."""
    result = verdict(
        pause=PauseWindow(start_ns=900_000_000, end_ns=1_500_000_000, resume_ms=2500.0),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=False),
    )
    assert result.axis_a == "failed-resume"
    assert result.answers_the_network is True
    assert result.axis_b == "beyond-gateway"


def test_a_pause_that_never_resumes_at_all_says_so() -> None:
    result = verdict(pause=PauseWindow(start_ns=900_000_000, end_ns=1_500_000_000, resume_ms=None))
    assert result.axis_a == "failed-resume"
    assert any("nothing arrived" in note for note in result.notes)


def test_a_machine_freeze_is_checked_before_the_ledger() -> None:
    """A freeze leaves the last segment closed but empty; the ledger alone would say 'send stall'."""
    result = verdict(
        machine=MachineEvidence(wall_vs_mono_divergence_ms=3000.0),
        ledger=LedgerEvidence(status="complete", covers_missing_range=False),
    )
    assert result.axis_a == "client-machine-sleep-or-freeze"
    assert result.answers_the_network is False


def test_a_reported_sleep_is_enough_even_without_divergence() -> None:
    result = verdict(machine=MachineEvidence(machine_sleep_detected=True))
    assert result.axis_a == "client-machine-sleep-or-freeze"


def test_ledger_with_entries_for_the_missing_range_means_the_path() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True,
                          family_flowing={"v4": False, "v6": True}),
    )
    assert result.axis_a == "path"
    assert result.answers_the_network is True


def test_ledger_without_entries_and_a_live_heartbeat_is_a_send_stall() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=False,
                              heartbeat_continued=True)
    )
    assert result.axis_a == "client-send-stall"
    assert result.answers_the_network is False


def test_ledger_without_entries_and_a_dead_heartbeat_is_a_sender_exit() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=False,
                              heartbeat_continued=False)
    )
    assert result.axis_a == "client-sender-exit"


@pytest.mark.parametrize("status", ["missing", "unclosed"])
def test_no_usable_ledger_is_insufficient_never_path(status: str) -> None:
    result = verdict(
        ledger=LedgerEvidence(status=status, covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=False),
    )
    assert result.axis_a == "insufficient-attribution"
    assert result.axis_b == "n/a", "an incomplete ledger must not license a network claim"
    assert any("never sufficient" in note for note in result.notes)


# ---------------------------------------------------------------------------------------
# Axes B and C, independently
# ---------------------------------------------------------------------------------------

def test_gateway_dark_is_gateway_local_not_wan() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=False, beyond_gateway_ok=False),
    )
    assert result.axis_b == "gateway-local"


def test_gateway_up_and_beyond_dark_is_beyond_gateway() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=False),
    )
    assert result.axis_b == "beyond-gateway"


def test_v4_silent_while_v6_flows_is_family_specific() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True,
                          family_flowing={"v4": False, "v6": True}),
    )
    assert result.axis_c == "family-specific"
    assert result.scope == "V4-ONLY"


def test_both_families_silent_is_family_common() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True,
                          family_flowing={"v4": False, "v6": False}),
    )
    assert result.axis_c == "family-common"
    assert result.scope == "BOTH"


def test_no_family_control_is_not_observed_not_guessed() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True, family_flowing={"v4": False}),
    )
    assert result.axis_c == "n/a"
    assert result.scope == "n/a"
    assert any("not observed" in note for note in result.notes)


def test_the_axes_do_not_short_circuit_each_other() -> None:
    """A total stall used to hide the family differential. Both must be reported."""
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=False, beyond_gateway_ok=False,
                          family_flowing={"v4": False, "v6": True}),
    )
    assert result.axis_b == "gateway-local"
    assert result.axis_c == "family-specific", "axis C must survive axis B's first match"


def test_reachable_on_both_sides_is_not_reported_as_no_evidence() -> None:
    """TCP fine on both sides while UDP is silent is a finding, not an absence of one."""
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True),
    )
    assert result.axis_b == "n/a"
    assert any("UDP-specific" in note for note in result.notes)
    assert not any("no gateway evidence" in note for note in result.notes)


def test_direction_is_reported_only_from_arrival_evidence() -> None:
    up_silent = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True, uplink_observed=False),
    )
    assert up_silent.direction == "uplink-silent"

    down_silent = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True, downlink_observed=False),
    )
    assert down_silent.direction == "downlink-silent", (
        "a request that arrived but whose reply never came back is the downlink leg"
    )

    both = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(uplink_observed=False, downlink_observed=False),
    )
    assert both.direction == "both-silent"


def test_direction_is_unknown_without_arrival_evidence() -> None:
    result = verdict(
        ledger=LedgerEvidence(status="complete", covers_missing_range=True),
        path=PathEvidence(gateway_tcp_ok=True, beyond_gateway_ok=True),
    )
    assert result.direction == "unknown", "reachability is not a direction"


# ---------------------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------------------

def test_the_vocabulary_is_closed() -> None:
    with pytest.raises(ValueError):
        Verdict(axis_a="wan-failure")
    with pytest.raises(ValueError):
        Verdict(axis_a="path", axis_b="internet")
    with pytest.raises(ValueError):
        Verdict(axis_a="path", direction="packet-loss")


def test_no_verdict_ever_says_loss_or_down_for_something_unmeasured() -> None:
    """The word 'loss' implies a measurement. Silence is what was seen."""
    for integrity in (Integrity(), Integrity(ring_dropped=1)):
        for ledger in (LedgerEvidence(), LedgerEvidence(status="complete", covers_missing_range=True)):
            rendered = verdict(integrity=integrity, ledger=ledger).render().lower()
            assert "loss" not in rendered
            assert "down:" not in rendered


def test_every_reachable_axis_value_is_in_its_vocabulary() -> None:
    samples = [
        verdict(),
        verdict(integrity=Integrity(pod_restart=True)),
        verdict(ledger=LedgerEvidence(status="complete", covers_missing_range=True)),
        verdict(pause=PauseWindow(start_ns=0, end_ns=2_000_000_000, resume_ms=5000.0)),
    ]
    for result in samples:
        assert result.axis_a in AXIS_A
        assert result.axis_b in AXIS_B
        assert result.axis_c in AXIS_C
        assert result.direction in DIRECTION


def test_the_verdict_serialises_for_the_report() -> None:
    payload = verdict().as_dict()
    for key in ("axis_a", "axis_b", "axis_c", "direction", "scope", "answers_the_network", "notes"):
        assert key in payload
