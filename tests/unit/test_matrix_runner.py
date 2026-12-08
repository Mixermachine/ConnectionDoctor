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


def test_no_cell_requests_a_rate_the_server_refuses() -> None:
    """Audio and soak are capped at 50 Hz; video and load at 200 Hz. A cell above its cap can never
    start, and a cell that cannot start is not coverage."""
    caps = {"audio": 50.0, "soak": 50.0, "video": 200.0, "load": 200.0}
    for cell in expand_matrix(duration_s=600):
        if cell.rate_hz is None:
            continue
        for mode in cell.modes:
            cap = caps.get(mode, 50.0)
            assert cell.rate_hz <= cap, (
                f"{cell.cell_id} asks for {cell.rate_hz} Hz on {mode}, above its {cap} Hz cap"
            )


def test_the_rate_probe_uses_a_mode_that_permits_it() -> None:
    cells = {c.cell_id: c for c in expand_matrix(duration_s=600)}
    for cfg in FAMILY_CONFIGS:
        cell = cells[f"rate-{cfg}"]
        assert cell.rate_hz == 200.0
        assert cell.modes == ("video",), "audio at 200 Hz is refused by design"
        assert cell.duration_s == 120


def test_a_multi_mode_preset_does_not_borrow_another_modes_rate() -> None:
    """Taking the maximum across modes applied video's 180 Hz to audio, which the server refuses."""
    cells = {c.cell_id: c for c in expand_matrix(duration_s=600)}
    meeting = cells["preset-meeting-v4"]
    assert meeting.rate_hz is None, "a multi-mode preset must not impose one mode's rate on another"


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


def test_a_stored_cell_can_be_re_analysed_without_the_server(tmp_path) -> None:
    """The stored JSON must contain the evidence, not only the conclusions.

    A result that keeps the derived numbers and throws away the buckets cannot be re-checked when the
    analyser changes, and a disputed figure becomes unarguable.
    """
    import json

    from tools.matrix import analyze
    from tools.matrix.run import CellRun, save_result

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}],
              "identity": {"received": 60, "expected": 100}}

    run = CellRun(cell_id="replay", valid=True, server_analysis=server,
                  analysis={"verdict": {"arrival": {"received": 60}}})
    path = save_result(str(tmp_path), run)

    stored = json.load(open(path, encoding="utf-8"))
    assert stored["server_analysis"]["buckets_1s"], "the evidence must survive to disk"

    replay = analyze.cell_verdict(
        "replay", ledger, stored["server_analysis"], families=["v4"]
    )
    assert replay["arrival"]["received"] == 60
    assert replay["arrival"]["not_arrived"] == 40
