"""The schedule is data, so it can be checked without a network -- and checked for honesty.

The matrix's most dangerous property is not its length, it is what it claims to have covered. Two
declared modes have no server implementation; a schedule that quietly omitted them would produce a
report implying seven modes were exercised when five were.
"""

from __future__ import annotations

import json

from tools.matrix.runner import (
    FAMILY_CONFIGS,
    NOT_IMPLEMENTED,
    Cell,
    check_stop_conditions,
    expand_matrix,
    load_results,
    next_cell,
    summarise,
    unimplemented_cells,
)


def test_every_family_configuration_appears_for_every_runnable_mode() -> None:
    cells = expand_matrix(duration_s=600)
    for mode in ("audio", "soak", "video"):
        for cfg in FAMILY_CONFIGS:
            assert any(c.cell_id == f"iso-{mode}-{cfg}" for c in cells), f"{mode}/{cfg} missing"


def test_the_two_unimplemented_modes_are_named_not_dropped() -> None:
    """Silence would read as coverage."""
    cells = unimplemented_cells()
    ids = {c.cell_id for c in cells}
    assert ids == {"unimpl-ws", "unimpl-control"}
    for cell in cells:
        assert cell.unimplemented, "an unimplemented cell must carry its reason"
        assert not cell.runnable
    assert "WebSocket" in NOT_IMPLEMENTED["ws"]
    assert "control_samples" in NOT_IMPLEMENTED["control"]


def test_the_schedule_has_no_duplicate_ids_and_no_parallel_cell_without_lanes() -> None:
    cells = expand_matrix(duration_s=600)
    ids = [c.cell_id for c in cells]
    assert len(ids) == len(set(ids))
    for cell in cells:
        if cell.kind == "parallel":
            assert len(cell.lanes) >= 2, "a parallel cell with one lane measures nothing new"


def test_the_summary_counts_what_will_actually_run() -> None:
    summary = summarise(expand_matrix(duration_s=600))
    assert summary["cells"] == 31
    assert summary["runnable"] == 31
    assert summary["by_kind"] == {"https": 3, "parallel": 4, "tls": 3, "udp": 21}
    assert 4.5 < summary["hours"] < 5.5


def test_the_rate_probe_is_short_on_purpose() -> None:
    cells = {c.cell_id: c for c in expand_matrix(duration_s=600)}
    for cfg in FAMILY_CONFIGS:
        assert cells[f"rate-{cfg}"].duration_s == 120
        assert cells[f"rate-{cfg}"].rate_hz == 200.0


# ---------------------------------------------------------------------------------------
# Stop conditions
# ---------------------------------------------------------------------------------------

def snapshot(uptime: float, *, writer_errors: int = 0, ring: int = 0) -> dict:
    return {
        "uptime_s": uptime,
        "writer_errors": writer_errors,
        "components": {"writer": {"errors": writer_errors}},
        "ring_dropped": ring,
    }


def test_a_pod_restart_aborts_and_says_so() -> None:
    abort = check_stop_conditions(snapshot(5000), snapshot(30))
    assert abort is not None
    assert abort.reason == "pod_restart"
    assert "uptime" in abort.detail


def test_writer_errors_abort_because_they_are_our_own_loss() -> None:
    abort = check_stop_conditions(snapshot(100), snapshot(400, writer_errors=2))
    assert abort is not None
    assert abort.reason == "writer_errors"


def test_a_ring_drop_aborts_because_the_number_would_be_wrong() -> None:
    abort = check_stop_conditions(snapshot(100), snapshot(400), ingest_stats={"ring_dropped": 3})
    assert abort is not None
    assert abort.reason == "ring_dropped"


def test_a_healthy_window_does_not_abort() -> None:
    assert check_stop_conditions(snapshot(100), snapshot(400), ingest_stats={"ring_dropped": 0}) is None


# ---------------------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------------------

def test_resume_skips_valid_cells_and_retries_invalid_ones(tmp_path) -> None:
    cells = expand_matrix(duration_s=60)
    results = {
        cells[0].cell_id: {"cell_id": cells[0].cell_id, "valid": True, "build_sha": "aaa"},
        cells[1].cell_id: {"cell_id": cells[1].cell_id, "valid": False, "build_sha": "aaa"},
    }
    assert next_cell(cells, results).cell_id == cells[1].cell_id


def test_a_cell_from_another_commit_is_stale_not_valid(tmp_path) -> None:
    cells = expand_matrix(duration_s=60)
    results = {cells[0].cell_id: {"cell_id": cells[0].cell_id, "valid": True, "build_sha": "old"}}
    assert next_cell(cells, results, rerun_stale_sha="new").cell_id == cells[0].cell_id
    assert next_cell(cells, results, rerun_stale_sha="old").cell_id != cells[0].cell_id


def test_loading_results_ignores_corrupt_files(tmp_path) -> None:
    (tmp_path / "good.json").write_text(json.dumps({"cell_id": "a", "valid": True}))
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "other.txt").write_text("ignored")
    results = load_results(str(tmp_path))
    assert list(results) == ["a"]
