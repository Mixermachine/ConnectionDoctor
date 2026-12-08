"""The `mode` field, and the preconditions that stop it over-claiming.

`hard-down` is the most consequential word this tool can print. Every fixture here is a case where a
plausible implementation would print it (or `half-open`) without the evidence that licenses it.
"""

from __future__ import annotations

import pytest

from src.analysis.classify import Legs, ModeEvidence, classify, decide_mode


# ---------------------------------------------------------------------------------------
# hard-down needs BOTH conditions
# ---------------------------------------------------------------------------------------

def test_hard_down_requires_a_failed_probe_and_a_ws_timeout() -> None:
    assert decide_mode("path", ModeEvidence(fresh_probe_failed=True, ws_timeout=True)) == "hard-down"


def test_a_failed_probe_alone_is_not_hard_down() -> None:
    """One moment of silence is not 'the internet is down' -- the brief forbids this misdiagnosis."""
    assert decide_mode("path", ModeEvidence(fresh_probe_failed=True)) == "not-observed"


def test_a_ws_timeout_alone_is_not_hard_down() -> None:
    assert decide_mode("path", ModeEvidence(ws_timeout=True)) == "not-observed"


# ---------------------------------------------------------------------------------------
# half-open needs the opposite family alive
# ---------------------------------------------------------------------------------------

def test_a_ws_timeout_with_the_other_family_alive_is_half_open() -> None:
    evidence = ModeEvidence(ws_timeout=True, ws_alive_other_family=True)
    assert decide_mode("path", evidence) == "half-open"


def test_a_ws_timeout_without_a_live_other_family_is_not_half_open() -> None:
    """Without the contrast, a timeout is indistinguishable from a total outage."""
    assert decide_mode("path", ModeEvidence(ws_timeout=True)) == "not-observed"


def test_hard_down_wins_over_half_open_when_both_are_supported() -> None:
    evidence = ModeEvidence(fresh_probe_failed=True, ws_timeout=True, ws_alive_other_family=True)
    assert decide_mode("path", evidence) == "hard-down"


# ---------------------------------------------------------------------------------------
# n/a when there is no path finding
# ---------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "axis_a",
    [
        "instrument-uncertain",
        "insufficient-attribution",
        "client-send-stall",
        "client-machine-sleep-or-freeze",
        "excluded:scheduled-pause",
    ],
)
def test_no_path_mode_without_a_path_finding(axis_a: str) -> None:
    evidence = ModeEvidence(fresh_probe_failed=True, ws_timeout=True)
    assert decide_mode(axis_a, evidence) == "n/a", (
        "a local fault must never carry a network mode"
    )


def test_failed_resume_is_a_path_finding_and_can_have_a_mode() -> None:
    assert decide_mode("failed-resume", ModeEvidence(fresh_probe_failed=True, ws_timeout=True)) == "hard-down"


def test_no_evidence_means_not_observed_not_n_a() -> None:
    assert decide_mode("path", None) == "not-observed"


# ---------------------------------------------------------------------------------------
# Legs
# ---------------------------------------------------------------------------------------

def test_legs_default_to_unobserved() -> None:
    """Silence is not evidence of itself: an unmeasured direction is not 'flowing'."""
    legs = Legs()
    assert legs.up == "unobserved"
    assert legs.down == "unobserved"


def test_a_total_uplink_silence_leaves_the_downlink_unobserved() -> None:
    """The composed verdict must not invent downlink evidence during a total stall."""
    verdict = classify(
        axis_a="path",
        axis_b="beyond-gateway",
        axis_c="family-common",
        legs=Legs(up="silent", down="unobserved"),
        evidence=ModeEvidence(fresh_probe_failed=True, ws_timeout=True),
        scope="BOTH",
    )
    assert verdict.legs.down == "unobserved"
    assert verdict.mode == "hard-down"
    assert any("unobserved leg(s): down" in note for note in verdict.notes)


def test_an_unknown_leg_state_is_refused() -> None:
    with pytest.raises(ValueError):
        Legs(up="lost")


# ---------------------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------------------

def test_the_rendered_verdict_matches_the_plan_shape() -> None:
    verdict = classify(
        axis_a="path",
        axis_b="beyond-gateway",
        axis_c="family-common",
        legs=Legs(up="silent", down="unobserved"),
        evidence=ModeEvidence(fresh_probe_failed=True, ws_timeout=True),
        scope="BOTH",
    )
    rendered = verdict.render()
    assert rendered.startswith("A:path B:beyond-gateway")
    assert "up:silent down:unobserved" in rendered
    assert "mode:hard-down" in rendered
    assert "loss" not in rendered.lower(), "the plan writes up:loss; this tool writes up:silent"


def test_the_verdict_serialises_and_flags_whether_it_is_a_network_claim() -> None:
    network = classify(axis_a="path", axis_b="beyond-gateway", axis_c="n/a")
    local = classify(axis_a="client-send-stall", axis_b="n/a", axis_c="n/a")
    assert network.as_dict()["is_network_claim"] is True
    assert local.as_dict()["is_network_claim"] is False
    assert local.as_dict()["mode"] == "n/a"
