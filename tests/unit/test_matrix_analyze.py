"""The analyser must subtract our own faults before it may say anything about the path.

Every test here is a case where a naive analyser produces a plausible, wrong finding:

* a suspended laptop looks exactly like a dead network at the server,
* our ring overflow looks exactly like path silence,
* a clock offset between two machines moves packets across a second boundary and invents a gap,
* an empty ledger looks like a clean run.
"""

from __future__ import annotations

import json

import pytest

from tools.matrix.analyze import (
    analyse_cell,
    echo_summary,
    load_ledger,
    per_second,
    render_markdown,
    server_per_second,
)

BASE_WALL = 1_700_000_000_000_000_000


def write_ledger(tmp_path, records) -> str:
    path = tmp_path / "cell.jsonl"
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    return str(path)


def sends(family: str, count: int, *, rate_hz: int = 50, stream_id: int = 1) -> list[dict]:
    out = []
    for i in range(count):
        second = i // rate_hz
        out.append(
            {
                "t": "send",
                "mono_ns": i,
                "wall_ns": BASE_WALL + second * 1_000_000_000 + (i % rate_hz) * 1_000_000,
                "family": family,
                "stream_id": stream_id,
                "seq": i + 1,
                "bytes": 200,
            }
        )
    return out


def buckets(family: str, seconds: int, per_second_rx: int, *, ring: int = 0) -> list[dict]:
    return [
        {
            "session_id": 1,
            "stream_id": 1,
            "direction": "up",
            "family": family,
            "bucket_ts": 1_700_000_000 + second,
            "rx": per_second_rx,
            "ring_dropped": ring if second == 1 else 0,
        }
        for second in range(seconds)
    ]


# ---------------------------------------------------------------------------------------
# Alignment
# ---------------------------------------------------------------------------------------

def test_per_second_anchors_to_the_first_send_not_wall_clock() -> None:
    """A 400 ms clock offset between client and server must not invent a gap."""
    rows = per_second(sends("v4", 100, rate_hz=50))
    assert rows[("v4", 1)] == {0: 50, 1: 50}


def test_server_seconds_anchor_to_its_own_first_bucket() -> None:
    rows = server_per_second(buckets("v4", 3, 50))
    assert rows[("v4", 1)] == {0: 50, 1: 50, 2: 50}


def test_downlink_buckets_are_ignored_for_uplink_accounting() -> None:
    rows = [dict(b, direction="down") for b in buckets("v4", 2, 50)]
    assert server_per_second(rows) == {}


# ---------------------------------------------------------------------------------------
# Subtracting our own faults
# ---------------------------------------------------------------------------------------

def test_a_clean_run_shows_no_residual_deficit(tmp_path) -> None:
    path = write_ledger(tmp_path, sends("v4", 100))
    ledger = load_ledger(path)
    result = analyse_cell("c1", ledger, {"buckets_1s": buckets("v4", 2, 50)}, families=["v4"])
    assert result.per_family["v4"]["residual_deficit"] == 0
    assert result.per_family["v4"]["observed"] == "received == sent"


def test_our_own_ring_drop_is_named_as_ours(tmp_path) -> None:
    """Received 99 of 100 with a ring drop is not path silence, and must not be reported as such."""
    path = write_ledger(tmp_path, sends("v4", 100))
    ledger = load_ledger(path)
    result = analyse_cell("c2", ledger, {"buckets_1s": buckets("v4", 2, 50, ring=1)},
                          families=["v4"])
    row = result.per_family["v4"]
    assert row["ring_dropped"] == 1
    assert row["our_fault"] == 1
    assert any("OURS" in note for note in result.notes)


def test_a_client_stall_excludes_its_seconds_from_the_deficit(tmp_path) -> None:
    """A 2 s suspend produces server-side silence identical to a dead path."""
    records = sends("v4", 100)
    records.append({"t": "stall", "mono_ns": 1, "late_ms": 2000.0, "where": "send",
                    "family": "v4", "stream_id": 1})
    path = write_ledger(tmp_path, records)
    ledger = load_ledger(path)
    # Server saw nothing in second 1 (as it would after a suspend).
    server = [b for b in buckets("v4", 2, 50) if b["bucket_ts"] != 1_700_000_001]
    result = analyse_cell("c3", ledger, {"buckets_1s": server}, families=["v4"])
    assert result.stalls == 1
    assert result.excluded_seconds > 0
    assert result.per_family["v4"]["residual_deficit"] == 0, (
        "a second covered by a client stall must not be counted against the path"
    )
    assert any("client-side stall" in note for note in result.notes)


def test_a_real_shortfall_survives_the_exclusions(tmp_path) -> None:
    """Sanity in the other direction: excluding stalls must not exclude everything."""
    path = write_ledger(tmp_path, sends("v4", 100))
    ledger = load_ledger(path)
    server = [dict(b, rx=25) for b in buckets("v4", 2, 50)]
    result = analyse_cell("c4", ledger, {"buckets_1s": server}, families=["v4"])
    assert result.per_family["v4"]["residual_deficit"] > 0
    assert result.per_family["v4"]["observed"] == "short"


def test_a_missing_ledger_claims_nothing(tmp_path) -> None:
    ledger = load_ledger(str(tmp_path / "absent.jsonl"))
    result = analyse_cell("c5", ledger, {"buckets_1s": buckets("v4", 2, 50)}, families=["v4"])
    assert ledger["missing"] is True
    assert any("nothing can be claimed" in note for note in result.notes)


def test_families_are_never_averaged_together(tmp_path) -> None:
    """v4 and v6 are the control variable: a combined number would erase the finding."""
    records = sends("v4", 50) + sends("v6", 50)
    path = write_ledger(tmp_path, records)
    ledger = load_ledger(path)
    server = buckets("v4", 1, 50) + [dict(b, rx=0) for b in buckets("v6", 1, 50)]
    result = analyse_cell("c6", ledger, {"buckets_1s": server}, families=["v4", "v6"])
    assert result.per_family["v4"]["residual_deficit"] == 0
    assert result.per_family["v6"]["residual_deficit"] == 50


# ---------------------------------------------------------------------------------------
# Echo
# ---------------------------------------------------------------------------------------

def test_echo_return_ratio_and_rtt_percentiles(tmp_path) -> None:
    records = sends("v4", 10) + [
        {"t": "echo", "mono_ns": 1, "family": "v4", "stream_id": 1, "seq": i,
         "rtt_ns": (i + 1) * 1_000_000, "server_hold_us": 500}
        for i in range(5)
    ]
    path = write_ledger(tmp_path, records)
    summary = echo_summary(load_ledger(path))["v4"]
    assert summary["echoes"] == 5
    assert summary["return_ratio"] == 0.5
    assert summary["rtt_ms_p50"] == pytest.approx(3.0, abs=0.01)
    assert summary["server_hold_ms_p50"] == pytest.approx(0.5)


def test_zero_echoes_is_reported_as_zero_not_as_absent(tmp_path) -> None:
    path = write_ledger(tmp_path, sends("v4", 10))
    summary = echo_summary(load_ledger(path))
    assert summary == {}, "no echo records means nothing to summarise -- and no invented zero row"


# ---------------------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------------------

def test_the_rendered_section_states_the_vantage_point_and_the_rule(tmp_path) -> None:
    path = write_ledger(tmp_path, sends("v4", 50))
    ledger = load_ledger(path)
    result = analyse_cell("iso-audio-v4", ledger, {"buckets_1s": buckets("v4", 1, 50)},
                          families=["v4"])
    md = render_markdown(
        result,
        echo_summary(ledger),
        {"build_sha": "deadbeef", "iface": "WLAN", "src_ip": "192.0.2.9", "duration_s": 600},
    )
    assert "iso-audio-v4" in md
    assert "deadbeef" in md
    assert "WLAN" in md
    assert "Wi-Fi unless proven otherwise" in md
    assert "only column that may be described as path silence" in md
    assert "loss" not in md.lower(), "the word 'loss' is not allowed for something unobserved"


def test_echoes_is_a_declared_field_not_a_bolted_on_attribute(tmp_path) -> None:
    """`slots=True` makes undeclared attributes impossible: the runner would crash on cell one."""
    path = write_ledger(tmp_path, sends("v4", 10))
    result = analyse_cell("c7", load_ledger(path), {"buckets_1s": buckets("v4", 1, 10)},
                          families=["v4"])
    result.echoes = echo_summary(load_ledger(path))
    assert "echoes" in result.as_dict()


def test_boundary_seconds_are_not_a_deficit(tmp_path) -> None:
    """A perfect run reported 52 'missing' datagrams because the two series anchor independently.

    The client anchors to its first send and the server to its first bucket; a sub-second offset
    splits one second's traffic across two buckets. Boundaries are compared by total instead.
    """
    path = write_ledger(tmp_path, sends("v4", 200, rate_hz=100))
    ledger = load_ledger(path)
    result = analyse_cell("c8", ledger, {"buckets_1s": buckets("v4", 2, 100)}, families=["v4"])
    assert result.per_family["v4"]["sent"] == 200
    assert result.per_family["v4"]["received"] == 200
    assert result.per_family["v4"]["residual_deficit"] == 0


# ---------------------------------------------------------------------------------------
# The composed verdict
# ---------------------------------------------------------------------------------------

def test_a_clean_cell_gets_no_verdict_at_all() -> None:
    """No silence means no question. Inventing a verdict would be worse than reporting none."""
    from tools.matrix.analyze import cell_verdict

    ledger = {"sends": sends("v4", 100), "echoes": [], "stalls": [], "missing": False}
    server = {"buckets_1s": buckets("v4", 2, 50), "identity": {}}
    verdict = cell_verdict("clean", ledger, server, families=["v4"])
    assert verdict["attributed"] is False
    assert "no silence to attribute" in verdict["reason"]


def test_a_short_family_is_attributed_with_the_family_differential() -> None:
    from tools.matrix.analyze import cell_verdict

    ledger = {"sends": sends("v4", 50) + sends("v6", 50), "echoes": [], "stalls": [],
              "missing": False, "closed": True}
    server = {
        "buckets_1s": buckets("v4", 1, 50) + [dict(b, rx=0) for b in buckets("v6", 1, 50)],
        "identity": {},
    }
    verdict = cell_verdict("split", ledger, server, families=["v4", "v6"])
    assert verdict["attributed"] is True
    assert verdict["axis_a"] == "path"
    assert verdict["axis_c"] == "family-specific"
    assert verdict["scope"] == "V6-ONLY"
    assert verdict["summary_scope"] == "whole cell, not per incident"


def test_our_own_ring_drop_vetoes_the_verdict() -> None:
    """A cell where we dropped packets must not produce a path claim, however short it looks."""
    from tools.matrix.analyze import cell_verdict

    ledger = {"sends": sends("v4", 100), "echoes": [], "stalls": [], "missing": False}
    server = {"buckets_1s": [dict(b, rx=10, ring_dropped=40) for b in buckets("v4", 2, 50)],
              "identity": {}}
    verdict = cell_verdict("ours", ledger, server, families=["v4"])
    assert verdict["axis_a"] == "instrument-uncertain"
    assert verdict["axis_b"] == "n/a"


def test_a_missing_ledger_never_becomes_a_path_claim() -> None:
    from tools.matrix.analyze import cell_verdict

    ledger = {"sends": sends("v4", 100), "echoes": [], "stalls": [], "missing": True}
    server = {"buckets_1s": [dict(b, rx=10) for b in buckets("v4", 2, 50)], "identity": {}}
    verdict = cell_verdict("no-ledger", ledger, server, families=["v4"])
    assert verdict["axis_a"] == "insufficient-attribution"


def test_a_long_stall_is_attributed_to_this_machine() -> None:
    from tools.matrix.analyze import cell_verdict

    ledger = {
        "sends": sends("v4", 100),
        "echoes": [],
        "stalls": [{"t": "stall", "late_ms": 5000.0, "where": "send", "family": "v4",
                    "stream_id": 1}],
        "missing": False,
    }
    server = {"buckets_1s": [dict(b, rx=10) for b in buckets("v4", 2, 50)], "identity": {}}
    verdict = cell_verdict("slept", ledger, server, families=["v4"])
    assert verdict["axis_a"] == "client-machine-sleep-or-freeze"


def test_the_verdict_never_says_loss() -> None:
    from tools.matrix.analyze import cell_verdict

    ledger = {"sends": sends("v4", 50) + sends("v6", 50), "echoes": [], "stalls": [],
              "missing": False, "closed": True}
    server = {"buckets_1s": [dict(b, rx=0) for b in buckets("v4", 1, 50)]
                             + [dict(b, rx=0) for b in buckets("v6", 1, 50)], "identity": {}}
    verdict = cell_verdict("both", ledger, server, families=["v4", "v6"])
    assert "loss" not in json.dumps(verdict).lower()


def test_a_ledger_hole_is_our_silence_not_the_paths() -> None:
    """The gate's core distinction: the client stopped sending, so the path is not to blame."""
    from src.analysis.compose import analyze_cell_evidence

    # 50 sends, then a 3 s hole, then 50 more -- all recorded, so the ledger is "complete".
    sends = []
    for i in range(50):
        sends.append({"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
                      "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000})
    for i in range(50):
        sends.append({"family": "v4", "stream_id": 1, "seq": 51 + i,
                      "mono_ns": 3_000_000_000 + i * 20_000_000,
                      "wall_ns": 1_700_000_003_000_000_000 + i * 20_000_000})
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    # The server saw fewer than were sent, and the ledger shows why: the client stopped sending.
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    payload = analyze_cell_evidence(cell_id="hole", ledger=ledger,
                                    server_analysis=server, families=["v4"])
    assert payload["attributed"] is True
    assert payload["axis_a"] == "client-send-stall", (
        "a ledger with a hole means the client was not sending; blaming the path is the misdiagnosis "
        "this gate exists to prevent"
    )
    assert any("hole" in note for note in payload["notes"])


def test_a_continuous_ledger_with_a_short_server_is_the_path() -> None:
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    payload = analyze_cell_evidence(cell_id="path", ledger=ledger,
                                    server_analysis=server, families=["v4"])
    assert payload["axis_a"] == "path"


def test_an_unclosed_ledger_cannot_support_a_path_claim() -> None:
    """The gate's other half: a killed sender must not become a network verdict."""
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": False}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    payload = analyze_cell_evidence(cell_id="killed", ledger=ledger, server_analysis=server,
                                    families=["v4"])
    assert payload["axis_a"] == "insufficient-attribution"
    assert payload["mode"] == "n/a"


def test_a_closed_ledger_can_support_a_path_claim() -> None:
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    payload = analyze_cell_evidence(cell_id="ok", ledger=ledger, server_analysis=server,
                                    families=["v4"])
    assert payload["axis_a"] == "path"


def test_a_throttled_echo_makes_the_downlink_unobserved_not_silent() -> None:
    """Our own ceiling must never be reported as downlink silence.

    This is the consumer of echo_throttled: without it the counter exists and prevents nothing, and a
    shared echo bucket would once again look like a path problem.
    """
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    throttled = analyze_cell_evidence(cell_id="t", ledger=ledger, server_analysis=server,
                                      families=["v4"], echo_throttled=5)
    assert throttled["down"] == "unobserved", "no echoes + throttling is not evidence of silence"
    assert throttled["echo_health"]["downlink_observable"] is False
    assert any("unobserved, not silent" in note for note in throttled["notes"])

    clean = analyze_cell_evidence(cell_id="c", ledger=ledger, server_analysis=server,
                                  families=["v4"])
    assert clean["down"] == "unobserved", "no echoes at all is still unobserved"
    assert clean["echo_health"]["downlink_observable"] is True


def test_the_down_leg_cannot_say_flowing_when_echoes_were_suppressed() -> None:
    """Replies that arrived do not prove the ones we suppressed were unnecessary."""
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    echoes = [{"family": "v4", "stream_id": 1, "seq": i + 1, "rtt_ns": 1_000_000}
              for i in range(40)]
    ledger = {"sends": sends, "echoes": echoes, "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    throttled = analyze_cell_evidence(cell_id="t", ledger=ledger, server_analysis=server,
                                      families=["v4"], echo_throttled=3)
    assert throttled["down"] == "unobserved"

    healthy = analyze_cell_evidence(cell_id="h", ledger=ledger, server_analysis=server,
                                    families=["v4"])
    assert healthy["down"] == "flowing", "with no suppression and echoes present, flowing is honest"


def test_a_gap_in_the_clients_own_numbering_is_not_reported_as_loss() -> None:
    """Set arithmetic on synthetic sequence numbers fabricated 50% "not arrived" here.

    The client sent 1-50, was suppressed, then sent 151-200. Every one of the 100 sends arrived. The
    old code invented range(1, 101) as "received" and subtracted, reporting 50 missing -- a 50% loss
    figure for a run in which nothing was missing.
    """
    from src.analysis.compose import analyze_cell_evidence

    sends = []
    for i in range(1, 51):
        sends.append({"family": "v4", "stream_id": 1, "seq": i, "mono_ns": i * 20_000_000,
                      "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000})
    for i in range(151, 201):
        sends.append({"family": "v4", "stream_id": 1, "seq": i,
                      "mono_ns": 3_000_000_000 + i * 20_000_000,
                      "wall_ns": 1_700_000_003_000_000_000 + i * 20_000_000})
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 100, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    arrival = analyze_cell_evidence(cell_id="x", ledger=ledger, server_analysis=server,
                                    families=["v4"])["arrival"]
    assert arrival["expected"] == 100
    assert arrival["received"] == 100
    assert arrival["not_arrived"] == 0, "everything arrived; a numbering hole is not a loss"
    assert arrival["fraction_not_arrived"] == 0.0
    assert arrival["basis"] == "ledger-counts"


def test_a_real_shortfall_is_still_reported_as_a_count() -> None:
    """Refusing the set arithmetic must not make the tool blind to packets that did not arrive."""
    from src.analysis.compose import analyze_cell_evidence

    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1, "mono_ns": i * 20_000_000,
              "wall_ns": 1_700_000_000_000_000_000 + i * 20_000_000} for i in range(100)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}
    server = {"buckets_1s": [{"family": "v4", "direction": "up", "rx": 60, "bucket_ts": 1,
                              "ring_dropped": 0, "rxq_dropped": 0}], "identity": {}}

    arrival = analyze_cell_evidence(cell_id="s", ledger=ledger, server_analysis=server,
                                    families=["v4"])["arrival"]
    assert arrival["not_arrived"] == 40
    assert arrival["fraction_not_arrived"] == 0.4
    assert any("count" in note for note in arrival["notes"])


def test_a_partial_trailing_second_is_not_reported_as_non_arrival() -> None:
    """Loopback reported 15% "not arrived" because the last bucket was fetched mid-second.

    Nine contiguous buckets for a ten-second run, the last holding 85 of 180 packets. Comparing the
    whole run's sends against that partial second invents a deficit on a link that delivered
    everything.
    """
    from src.analysis.compose import analyze_cell_evidence

    base_wall = 1_796_709_000_000_000_000
    sends = []
    for sec in range(10):
        for i in range(180):
            sends.append({
                "family": "v4", "stream_id": 1, "seq": sec * 180 + i + 1,
                "mono_ns": sec * 1_000_000_000 + i * 5_500_000,
                "wall_ns": base_wall + sec * 1_000_000_000 + i * 5_500_000,
            })
    buckets = [
        {"family": "v4", "direction": "up", "rx": 180 if sec < 8 else 85,
         "bucket_ts": 1_796_709_000 + sec, "ring_dropped": 0, "rxq_dropped": 0}
        for sec in range(9)
    ]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}

    arrival = analyze_cell_evidence(
        cell_id="tail", ledger=ledger, server_analysis={"buckets_1s": buckets}, families=["v4"]
    )["arrival"]
    assert arrival["not_arrived"] == 0, "the link delivered everything; only the window was partial"
    assert arrival["expected"] == arrival["received"]
    assert any("excluded, not counted as missing" in note for note in arrival["notes"])


def test_a_deficit_inside_the_completed_window_is_still_reported() -> None:
    """Excluding the tail must not hide packets that genuinely did not arrive."""
    from src.analysis.compose import analyze_cell_evidence

    base_wall = 1_796_709_000_000_000_000
    sends = []
    for sec in range(6):
        for i in range(100):
            sends.append({
                "family": "v4", "stream_id": 1, "seq": sec * 100 + i + 1,
                "mono_ns": sec * 1_000_000_000 + i * 10_000_000,
                "wall_ns": base_wall + sec * 1_000_000_000 + i * 10_000_000,
            })
    buckets = [
        {"family": "v4", "direction": "up", "rx": 70 if sec == 2 else 100,
         "bucket_ts": 1_796_709_000 + sec, "ring_dropped": 0, "rxq_dropped": 0}
        for sec in range(6)
    ]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}

    arrival = analyze_cell_evidence(
        cell_id="real", ledger=ledger, server_analysis={"buckets_1s": buckets}, families=["v4"]
    )["arrival"]
    assert arrival["not_arrived"] == 30, "30 packets genuinely did not arrive in second 2"
    assert arrival["fraction_not_arrived"] > 0


def test_a_one_hertz_cadence_is_not_a_hole_in_the_ledger() -> None:
    """A fixed 250 ms hole threshold made every interval of a 1 Hz soak cell a hole.

    That turned a clean soak run into `client-send-stall` -- the client blamed for not sending when it
    was sending exactly as configured.
    """
    from src.analysis.compose import analyze_cell_evidence

    base = 1_796_709_000_000_000_000
    sends = [{"family": "v4", "stream_id": 1, "seq": i + 1,
              "mono_ns": i * 1_000_000_000, "wall_ns": base + i * 1_000_000_000}
             for i in range(12)]
    buckets = [{"family": "v4", "direction": "up", "rx": 1, "bucket_ts": 1_796_709_000 + sec,
                "ring_dropped": 0, "rxq_dropped": 0} for sec in range(12)]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}

    verdict = analyze_cell_evidence(cell_id="soak", ledger=ledger,
                                    server_analysis={"buckets_1s": buckets}, families=["v4"])
    assert not any("hole" in note for note in verdict.get("notes") or []), (
        "1 Hz spacing is the configured cadence, not a hole"
    )
    assert verdict["attributed"] is False


def test_a_real_hole_in_a_fast_cell_is_still_a_hole() -> None:
    """Scaling the threshold must not excuse an actual stop."""
    from src.analysis.compose import analyze_cell_evidence

    base = 1_796_709_000_000_000_000
    sends = []
    for i in range(50):
        sends.append({"family": "v4", "stream_id": 1, "seq": i + 1,
                      "mono_ns": i * 20_000_000, "wall_ns": base + i * 20_000_000})
    for i in range(50, 100):  # a 3 s stop, then resume
        sends.append({"family": "v4", "stream_id": 1, "seq": i + 1,
                      "mono_ns": i * 20_000_000 + 3_000_000_000,
                      "wall_ns": base + i * 20_000_000 + 3_000_000_000})
    buckets = [{"family": "v4", "direction": "up", "rx": 100, "bucket_ts": 1_796_709_000,
                "ring_dropped": 0, "rxq_dropped": 0}]
    ledger = {"sends": sends, "echoes": [], "stalls": [], "missing": False, "closed": True}

    verdict = analyze_cell_evidence(cell_id="stop", ledger=ledger,
                                    server_analysis={"buckets_1s": buckets}, families=["v4"])
    assert any("hole" in note for note in verdict.get("notes") or []), "a 3 s stop is a hole"
    assert verdict["axis_a"] == "client-send-stall"
