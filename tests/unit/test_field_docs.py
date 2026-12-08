"""Phase 8 documents: the runbook must not over-promise, and the checklist must be usable.

A runbook that says "a clean run proves the line is fine" is worse than no runbook, because it will be
quoted. These tests hold the documents to the same rule as the code: observed, not inferred.
"""

from __future__ import annotations

import pathlib

RUNBOOK = pathlib.Path("docs/runbook.md").read_text(encoding="utf-8")
CHECKLIST = pathlib.Path("docs/field-checklist.md").read_text(encoding="utf-8")


def test_the_runbook_states_that_a_clean_run_is_not_proof_about_teams() -> None:
    assert "certifies **this probe's path only**" in RUNBOOK
    assert "does not formally exclude a Teams-specific route" in RUNBOOK


def test_the_runbook_forbids_deploying_while_armed() -> None:
    """A deploy restarts the pod and clears the grant: it would destroy a run in progress."""
    assert "A deploy restarts the pod and clears it" in RUNBOOK
    assert "do not deploy" in RUNBOOK.lower()


def test_the_runbook_has_a_table_of_what_each_verdict_does_not_prove() -> None:
    for verdict in ("client-send-stall", "path", "hard-down", "half-open", "not-observed"):
        assert verdict in RUNBOOK, verdict
    assert "does **not** prove" in RUNBOOK


def test_the_runbook_lists_the_known_limits() -> None:
    for limit in ("timing floor", "One vantage point", "router or NAT counters", "CGNAT"):
        assert limit in RUNBOOK, limit


def test_the_runbook_never_uses_the_word_loss_for_an_observation() -> None:
    """The word may appear only inside a quoted Teams field name or a negative statement."""
    for line in RUNBOOK.splitlines():
        if "loss" in line.lower():
            allowed = (
                "Teams" in line
                or "did not arrive" in line
                or "never write" in line
                or "packet loss" in line.lower()
            )
            assert allowed, f"unqualified 'loss' in the runbook: {line!r}"


def test_the_checklist_carries_the_brief_questions() -> None:
    """Brief §9 asks specific questions; a checklist that drops them cannot answer them later."""
    for question in ("how long was the silence", "every call, or occasional",
                     "still hear each other", "Wi-Fi or wired", "Call health"):
        assert question.lower() in CHECKLIST.lower(), question


def test_the_checklist_has_the_call_health_field() -> None:
    assert "teams_call_health" in CHECKLIST


def test_the_checklist_allows_unsure() -> None:
    """A guess recorded as fact gets quoted later as evidence."""
    assert "Unsure" in CHECKLIST or "unsure" in CHECKLIST
    assert '"Unsure" is a valid answer' in CHECKLIST


def test_the_checklist_forbids_the_word_loss() -> None:
    assert "Never write \"loss\"" in CHECKLIST


MATRIX_RUNS = pathlib.Path("docs/matrix-runs.md").read_text(encoding="utf-8")


def test_the_matrix_record_separates_loopback_from_network_evidence() -> None:
    """A loopback row proves the machinery; it must never be quoted as evidence about a line."""
    # The sentence wraps across lines in the markdown, so match the line, not the wrapped phrase.
    assert "loopback row is never quoted as network evidence" in MATRIX_RUNS
    assert "**not run: needs an armed grant**" in MATRIX_RUNS


def test_the_matrix_record_says_every_cell_needs_a_grant() -> None:
    assert "Every one of the 31 cells is unrunnable without a grant" in MATRIX_RUNS


def test_the_matrix_record_requires_the_deployed_sha() -> None:
    """D14: a cell from another SHA is `stale`, not `valid`."""
    assert "must record the deployed SHA" in MATRIX_RUNS
    assert "`stale`, not `valid`" in MATRIX_RUNS


def test_the_matrix_record_names_the_gate_cell_and_its_expectations() -> None:
    assert "iso-audio-dual" in MATRIX_RUNS
    assert "residual deficit 0 on both families" in MATRIX_RUNS
