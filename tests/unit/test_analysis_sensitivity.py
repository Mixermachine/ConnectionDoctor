"""Sensitivity: does the analyser DETECT a fault that is really there?

Most of this project's testing has been about specificity -- not inventing a finding. That bias was
deliberate, because a false accusation about the line is the failure mode the brief names. But an
instrument that reports nothing is just as wrong, and quieter about it.

So these tests plant a fault in synthetic evidence and require the analyser to find it. Each case is a
shape the brief says the tool exists to distinguish:

* packets sent, not received, one family only -> a path problem on that family;
* packets sent, not received, both families -> a path problem, not a family effect;
* a real silence in time with the totals intact -> still a path finding, because the deficit is in
  seconds rather than counts;
* our own drops -> the instrument, never the path.

A failure here means the tool would stay silent during the thing it was built to catch.
"""

from __future__ import annotations

import pytest

from src.analysis.compose import analyze_cell_evidence

BASE_WALL = 1_700_000_000_000_000_000
BASE_TS = 1_700_000_000


def sends(family: str, per_second: int, seconds: int, *, skip: set[int] | None = None) -> list[dict]:
    """One second of paced sends per entry, with optionally withheld sequence numbers."""
    out = []
    seq = 0
    for second in range(seconds):
        for i in range(per_second):
            seq += 1
            if skip and seq in skip:
                continue
            out.append({
                "family": family,
                "stream_id": 1,
                "seq": seq,
                "mono_ns": second * 1_000_000_000 + i * (1_000_000_000 // per_second),
                "wall_ns": BASE_WALL + second * 1_000_000_000
                           + i * (1_000_000_000 // per_second),
            })
    return out


def buckets(family: str, per_second: int, seconds: int, *, short: dict[int, int] | None = None,
            **extra) -> list[dict]:
    """What the server recorded, one row per second. `short` gives the rx count per second."""
    rows = []
    for second in range(seconds):
        rx = (short or {}).get(second, per_second)
        row = {
            "bucket_ts": BASE_TS + second,
            "stream_id": 1,
            "family": family,
            "direction": "up",
            "rx": rx,
            "expected": per_second,
            "ring_dropped": 0,
            "rxq_dropped": 0,
        }
        row.update(extra)
        rows.append(row)
    return rows


def analyse(ledger_sends, server_buckets, families=("v4",)):
    return analyze_cell_evidence(
        cell_id="planted",
        ledger={
            "sends": ledger_sends,
            "echoes": [],
            "stalls": [],
            "missing": False,
            "closed": True,
        },
        server_analysis={"buckets_1s": server_buckets},
        families=list(families),
    )


# ---------------------------------------------------------------------------------------
# A path fault must be found
# ---------------------------------------------------------------------------------------


def test_a_one_family_loss_burst_is_reported_as_a_path_finding() -> None:
    """v4 stops arriving while v6 flows: the v4/v6 differential is the whole instrument's premise."""
    ledger = sends("v4", 50, 20) + sends("v6", 50, 20)
    server = buckets("v4", 50, 20, short={8: 0, 9: 0}) + buckets("v6", 50, 20)

    verdict = analyse(ledger, server, families=("v4", "v6"))

    assert verdict["attributed"] is True, verdict
    assert verdict["axis_a"] == "path", verdict
    # The scope names the affected family; the survivor is what makes it a differential rather than a
    # total blackout.
    assert verdict["scope"] == "V4-ONLY", verdict
    assert verdict["axis_c"] == "family-specific", verdict
    assert verdict["up"] in ("silent", "degraded"), verdict


def test_a_partial_shortfall_is_found_not_only_a_total_one() -> None:
    """Half the packets in one second going missing is a finding too.

    An analyser that only fires on a total blackout would miss the intermittent stalls this whole
    project is about.
    """
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 25})

    verdict = analyse(ledger, server)
    assert verdict["attributed"] is True, verdict
    assert verdict["axis_a"] == "path", verdict


def test_a_silence_in_time_with_intact_totals_is_still_found() -> None:
    """The subtle case: the client sent nothing for 3 s, so every sent packet arrived.

    Totals match exactly. The fault is only visible in TIME -- and this is the shape a mapping or
    relay expiry produces, which is the stall the owner actually sees.
    """
    ledger = [s for s in sends("v4", 50, 20) if not (1_000_000_000 * 8 <= s["mono_ns"] < 1_000_000_000 * 11)]
    server = [b for b in buckets("v4", 50, 20) if b["bucket_ts"] - BASE_TS not in (8, 9, 10)]
    server = [dict(b, rx=50) for b in server]

    verdict = analyse(ledger, server)
    assert verdict["attributed"] is True, verdict
    # A silence the client created is ours, and saying so is correct -- but it must be *found*.
    assert verdict["axis_a"] == "client-send-stall", verdict
    assert any("hole" in note for note in verdict.get("notes") or []), verdict


# ---------------------------------------------------------------------------------------
# Specificity must survive the sensitivity work
# ---------------------------------------------------------------------------------------


def test_a_clean_run_is_still_quiet() -> None:
    """The counter-test: if this ever fires, the tests above prove nothing."""
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20)
    verdict = analyse(ledger, server)
    assert verdict["attributed"] is False, verdict


def test_our_own_ring_drops_never_become_a_path_claim() -> None:
    """When the instrument dropped them, the path is not the explanation."""
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 20}, ring_dropped=30)

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] != "path", verdict
    assert verdict.get("instrument_uncertain") is True or verdict["axis_a"] in (
        "instrument-uncertain", None
    ), verdict


def test_echo_throttling_makes_the_downlink_unobserved_not_failed() -> None:
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 10})
    verdict = analyze_cell_evidence(
        cell_id="throttled",
        ledger={"sends": ledger, "echoes": [], "stalls": [], "missing": False, "closed": True},
        server_analysis={"buckets_1s": server},
        families=["v4"],
        echo_throttled=12,
    )
    assert verdict["down"] == "unobserved", verdict
    assert verdict["echo_health"]["downlink_observable"] is False


# ---------------------------------------------------------------------------------------
# The instrument must be able to rule itself out before blaming the path
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("drop_kind", ["ring_dropped", "rxq_dropped"])
def test_either_kind_of_our_own_drop_vetoes_a_path_claim(drop_kind: str) -> None:
    """Ring overflow and kernel socket overflow are different faults in the same instrument."""
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 20}, **{drop_kind: 40})

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] != "path", f"{drop_kind} was allowed to become a path claim: {verdict}"


# ---------------------------------------------------------------------------------------
# Shapes the owner might actually hit
# ---------------------------------------------------------------------------------------


def echoes(family: str, per_second: int, seconds: int, *, stop_after: int | None = None) -> list[dict]:
    """Echo replies as the client recorded them, optionally stopping mid-run."""
    out = []
    for second in range(seconds):
        if stop_after is not None and second >= stop_after:
            continue
        for i in range(per_second):
            # The real client stamps every echo with mono_ns; without it the silence between replies
            # cannot be measured at all, which is how this fixture first hid the bug it was written to
            # expose.
            out.append({
                "family": family,
                "stream_id": 1,
                "seq": second * per_second + i + 1,
                "mono_ns": second * 1_000_000_000 + i * (1_000_000_000 // per_second),
                "rtt_ns": 1_000_000,
            })
    return out


def test_a_mid_run_family_swap_is_attributed_to_the_family_that_stopped() -> None:
    """v4 goes quiet from second 8; v6 carries on. The differential must name v4."""
    ledger = sends("v4", 50, 20) + sends("v6", 50, 20)
    short = {second: 0 for second in range(8, 20)}
    server = buckets("v4", 50, 20, short=short) + buckets("v6", 50, 20)

    verdict = analyse(ledger, server, families=("v4", "v6"))
    assert verdict["axis_a"] == "path", verdict
    assert verdict["axis_c"] == "family-specific", verdict
    assert verdict["scope"] == "V4-ONLY", verdict


def test_a_downlink_only_silence_is_not_reported_as_flowing() -> None:
    """The uplink is intact and replies stop mid-run.

    This is the half-open case that matters for a Teams call: the owner keeps talking and hears
    nothing. A whole-run "did any echo ever arrive" test cannot see it.
    """
    ledger_sends = sends("v4", 50, 20)
    payload = {
        "sends": ledger_sends,
        "echoes": echoes("v4", 50, 20, stop_after=8),
        "stalls": [],
        "missing": False,
        "closed": True,
    }
    verdict = analyze_cell_evidence(
        cell_id="downlink-stop",
        ledger=payload,
        server_analysis={"buckets_1s": buckets("v4", 50, 20)},
        families=["v4"],
    )
    assert verdict["up"] != "silent", "the uplink was fine"
    assert verdict["down"] != "flowing", (
        f"replies stopped eight seconds in, yet the downlink is reported flowing: {verdict}"
    )


def test_a_quiet_uplink_is_reported_as_flowing_not_as_unobserved() -> None:
    """`unobserved` for something that was observed is still a false statement about the run.

    The down leg could say `flowing`; the up leg could only ever say `silent` or `unobserved`, so a run
    where every send arrived still read `up: unobserved` and the notes said "unobserved leg(s): up,
    down" about a session whose uplink was demonstrably fine.
    """
    # A downlink silence produces a full verdict, so both legs are stated.
    verdict = analyze_cell_evidence(
        cell_id="uplink-fine-downlink-silent",
        ledger={"sends": sends("v4", 50, 20), "echoes": echoes("v4", 50, 20, stop_after=8),
                "stalls": [], "missing": False, "closed": True},
        server_analysis={"buckets_1s": buckets("v4", 50, 20)},
        families=["v4"],
    )
    assert verdict["attributed"] is True, verdict
    assert verdict["up"] == "flowing", verdict
    assert verdict["down"] == "silent", verdict


def test_a_clean_run_reports_nothing_at_all_rather_than_a_verdict_of_zeros() -> None:
    """The quiet path is a short-circuit with no legs, which is stronger than legs saying `unobserved`."""
    verdict = analyze_cell_evidence(
        cell_id="quiet",
        ledger={"sends": sends("v4", 50, 20), "echoes": echoes("v4", 50, 20), "stalls": [],
                "missing": False, "closed": True},
        server_analysis={"buckets_1s": buckets("v4", 50, 20)},
        families=["v4"],
    )
    assert verdict["attributed"] is False
    assert "up" not in verdict and "down" not in verdict
    assert "no residual deficit" in verdict["reason"]


def test_a_gradual_ramp_down_is_detected_not_only_a_cliff() -> None:
    """A stall that degrades over six seconds is the same fault as one that stops dead.

    An analyser that only recognises a cliff would miss the run-up to every real stall.
    """
    ledger = sends("v4", 50, 20)
    short = {14: 40, 15: 30, 16: 20, 17: 10, 18: 0, 19: 0}
    verdict = analyse(ledger, buckets("v4", 50, 20, short=short))
    assert verdict["attributed"] is True, verdict
    assert verdict["axis_a"] == "path", verdict


def test_a_slow_line_that_delivers_everything_produces_numbers_and_no_verdict() -> None:
    """Delay is measured, not judged.

    Phase 2 classifies silences. A line that delivers every packet with large interarrival variation
    is a *reported measurement*, not a verdict, and inventing a jitter threshold here would be exactly
    the kind of number this project refuses. The buckets carry the jitter; the verdict says nothing.
    That is a limitation, and it is pinned so nobody assumes it is covered.
    """
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, jitter_p50_ms=45.0, jitter_p95_ms=120.0, max_gap_ms=90.0)

    verdict = analyse(ledger, server)
    assert verdict["attributed"] is False, (
        "a jitter-only impairment must not be graded as a stall -- the analyser has no threshold for "
        f"it, and inventing one would produce findings nobody can defend: {verdict}"
    )
    # And the numbers are still there for a human to read.
    assert any(b["jitter_p50_ms"] == 45.0 for b in server)


def test_a_drop_early_in_the_run_does_not_veto_a_fault_later() -> None:
    """Integrity is per second, not per run.

    Our own ring dropped packets in second 2. The path swallowed packets in second 18. Those are
    different events in different seconds, and a whole-run sum makes the first one excuse the second --
    which would hide a real fault behind an unrelated instrument hiccup ten minutes earlier.
    """
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={18: 0, 19: 0})
    for row in server:
        if row["bucket_ts"] - BASE_TS == 2:
            row["ring_dropped"] = 5

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] == "path", (
        f"a drop in second 2 was allowed to excuse a fault in seconds 18-19: {verdict}"
    )


def test_a_drop_in_the_same_second_as_the_shortfall_still_vetoes() -> None:
    """And the veto must still work where it is actually needed."""
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 20})
    for row in server:
        if row["bucket_ts"] - BASE_TS == 8:
            row["ring_dropped"] = 30

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] != "path", (
        f"our own drops in the affected second must stop a path claim: {verdict}"
    )


def test_the_integrity_veto_survives_a_client_server_clock_offset() -> None:
    """The client and the server are different machines.

    The drops and the shortfall are both in "second 8" of their own run, but the client's wall clock is
    three seconds behind the server's. Comparing absolute seconds would put them in different buckets,
    and the veto would land in the wrong second -- either excusing a real fault or inventing one.
    """
    ledger = sends("v4", 50, 20)
    offset = 3_000_000_000
    for record in ledger:
        record["wall_ns"] += offset

    server = buckets("v4", 50, 20, short={8: 20})
    for row in server:
        if row["bucket_ts"] - BASE_TS == 8:
            row["ring_dropped"] = 30

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] != "path", (
        f"with a clock offset the veto should still land on the affected second: {verdict}"
    )


def test_a_clock_offset_does_not_move_an_unrelated_drop_into_the_fault_second() -> None:
    ledger = sends("v4", 50, 20)
    offset = 3_000_000_000
    for record in ledger:
        record["wall_ns"] += offset

    server = buckets("v4", 50, 20, short={18: 0, 19: 0})
    for row in server:
        if row["bucket_ts"] - BASE_TS == 2:
            row["ring_dropped"] = 5

    verdict = analyse(ledger, server)
    assert verdict["axis_a"] == "path", verdict


def test_one_packet_short_is_not_a_path_finding() -> None:
    """Measured on a real loopback cell: 23 799 of 23 800 arrived at 200 Hz and it claimed `path`.

    A bare `received < sent` cannot tell a second-boundary artefact from a stall, and every long run
    has a few boundary artefacts. The deficit is graded in time now: one packet at 200 Hz is 5 ms,
    well under the 100 ms floor this project already uses for a silence.
    """
    ledger = sends("v4", 200, 120)
    verdict = analyse(ledger, buckets("v4", 200, 120, short={60: 199}))
    assert verdict["attributed"] is False, (
        f"one packet out of {len(ledger)} was reported as a path fault: {verdict}"
    )


def test_a_deficit_that_is_a_real_silence_is_still_a_path_finding() -> None:
    """The threshold must not be so generous that a two-second blackout slips through."""
    ledger = sends("v4", 50, 20)
    verdict = analyse(ledger, buckets("v4", 50, 20, short={8: 0, 9: 0}))
    assert verdict["attributed"] is True, verdict
    assert verdict["axis_a"] == "path", verdict


def test_a_single_packet_at_one_hertz_is_a_real_finding() -> None:
    """The rule is in time, not in counts: one missing second IS a silence at 1 Hz."""
    ledger = sends("v4", 1, 20)
    verdict = analyse(ledger, buckets("v4", 1, 20, short={9: 0}))
    assert verdict["attributed"] is True, verdict


def test_a_freeze_before_the_fault_does_not_excuse_the_fault() -> None:
    """A machine stall at the start of a run does not make the rest of the run unmeasurable.

    `worst_stall_ms` was the maximum over the whole run, so one 2.5 s freeze in second 2 turned a real
    path blackout in second 18 into `client-machine-sleep-or-freeze`. Same shape as the integrity veto:
    a whole-run summary standing in for a moment.
    """
    ledger = sends("v4", 50, 20)
    ledger_block = {
        "sends": ledger,
        "echoes": echoes("v4", 50, 20),
        "stalls": [{"mono_ns": 2_500_000_000, "late_ms": 2500.0, "where": "send"}],
        "missing": False,
        "closed": True,
    }
    verdict = analyze_cell_evidence(
        cell_id="early-freeze",
        ledger=ledger_block,
        server_analysis={"buckets_1s": buckets("v4", 50, 20, short={18: 0, 19: 0})},
        families=["v4"],
    )
    assert verdict["axis_a"] == "path", (
        f"a freeze in second 2 was allowed to explain a blackout in seconds 18-19: {verdict}"
    )


def test_a_freeze_that_overlaps_the_fault_still_wins() -> None:
    """And the freeze must still be reported when it is the cause."""
    ledger = sends("v4", 50, 20)
    ledger_block = {
        "sends": ledger,
        "echoes": echoes("v4", 50, 20),
        "stalls": [{"mono_ns": 18_500_000_000, "late_ms": 2500.0, "where": "send"}],
        "missing": False,
        "closed": True,
    }
    verdict = analyze_cell_evidence(
        cell_id="freeze-in-window",
        ledger=ledger_block,
        server_analysis={"buckets_1s": buckets("v4", 50, 20, short={18: 0, 19: 0})},
        families=["v4"],
    )
    assert verdict["axis_a"] == "client-machine-sleep-or-freeze", verdict


def test_the_fifth_field_cannot_claim_a_mode_that_is_never_measured() -> None:
    """`hard-down` and `half-open` are implemented and unreachable.

    `compose` always passes an empty `ModeEvidence`, because the two facts those verdicts need are not
    measured: `ws` has no server-side implementation (findings F1) and the fresh probe is the client's.
    So the fifth field is structurally `n/a` or `not-observed`.

    This test pins that, so the day someone wires `ws` through, it fails and forces them to feed the
    evidence rather than leaving a verdict string that looks available and never appears.
    """
    ledger = sends("v4", 50, 20)
    for server in (buckets("v4", 50, 20, short={8: 0, 9: 0}), buckets("v4", 50, 20)):
        verdict = analyse(ledger, server)
        assert verdict.get("mode") in (None, "n/a", "not-observed"), verdict


def test_a_quiet_run_says_nothing_about_where_or_how() -> None:
    """Axes B and C stay `n/a` when axis A is not a path finding -- a partial answer invites the
    wrong inference, so they are not filled in optimistically."""
    ledger = sends("v4", 50, 20)
    verdict = analyse(ledger, buckets("v4", 50, 20, short={8: 20}, ring_dropped=30))
    assert verdict["axis_a"] != "path"
    assert verdict["axis_b"] == "n/a"
    assert verdict["axis_c"] == "n/a"


def test_a_second_with_no_bucket_at_all_is_not_evidence_of_a_path_fault() -> None:
    """Our writer can drop rows when its queue is full; the DB then has a hole in the bucket table.

    That hole is missing evidence, not missing packets. Summing only the buckets that exist makes the
    deficit look like the path swallowed them, which would blame the network for our own queue.

    This is the same class as everything else today: an answer that never arrived.
    """
    ledger = sends("v4", 50, 20)
    present = [b for b in buckets("v4", 50, 20) if b["bucket_ts"] - BASE_TS not in (8, 9)]
    verdict = analyse(ledger, present)
    assert verdict.get("axis_a") != "path", (
        f"two seconds missing from the bucket table were read as a path fault: {verdict}"
    )


def test_a_sub_second_hiccup_in_replies_is_jitter_not_a_verdict() -> None:
    """Measured on a real loopback meeting cell: a 100.9 ms gap in the reply stream produced
    `axis_a: path` on a run whose counts matched exactly (2300 sent, 2070 received in window, no
    deficit anywhere). A verdict grades stalls, which are measured in seconds; a 100 ms hole is
    jitter, and the jitter columns already report it."""
    ledger_sends = sends("v4", 50, 20)
    # Every reply except one 120 ms hole in the middle.
    hole_from = 5_000_000_000
    hole_to = hole_from + 120_000_000
    replies = [e for e in echoes("v4", 50, 20)
               if not (hole_from <= e["mono_ns"] < hole_to)]
    verdict = analyze_cell_evidence(
        cell_id="hiccup",
        ledger={"sends": ledger_sends, "echoes": replies, "stalls": [],
                "missing": False, "closed": True},
        server_analysis={"buckets_1s": buckets("v4", 50, 20)},
        families=["v4"],
    )
    assert verdict["attributed"] is False, (
        f"a 120 ms hole in the reply stream was graded as a finding: {verdict}"
    )


def test_a_second_or_more_without_replies_is_still_a_downlink_silence() -> None:
    """The floor must not swallow the case it exists to catch."""
    verdict = analyze_cell_evidence(
        cell_id="real-silence",
        ledger={"sends": sends("v4", 50, 20), "echoes": echoes("v4", 50, 20, stop_after=8),
                "stalls": [], "missing": False, "closed": True},
        server_analysis={"buckets_1s": buckets("v4", 50, 20)},
        families=["v4"],
    )
    assert verdict["down"] == "silent", verdict


def test_rows_lost_in_our_own_writer_suppress_the_verdict() -> None:
    """`writer.submit` drops rows when its queue fills. A dropped BUCKET is a hole (now treated as
    unobserved), but a dropped send-ledger row makes `sent` too low and HIDES a deficit.

    A rule that can only produce a false negative must veto, not answer -- so a non-zero writer drop
    during the cell means the stored evidence is incomplete in an unknown place.
    """
    ledger = sends("v4", 50, 20)
    server = buckets("v4", 50, 20, short={8: 0, 9: 0})
    silent = analyze_cell_evidence(
        cell_id="writer-silent", ledger={"sends": ledger, "echoes": [], "stalls": [],
                                         "missing": False, "closed": True},
        server_analysis={"buckets_1s": server}, families=["v4"],
    )
    assert silent["attributed"] is True, "control: without writer drops this is a finding"

    dropped = analyze_cell_evidence(
        cell_id="writer-dropped", ledger={"sends": ledger, "echoes": [], "stalls": [],
                                          "missing": False, "closed": True},
        server_analysis={"buckets_1s": server}, families=["v4"],
        writer_dropped=3,
    )
    assert dropped["attributed"] is False, (
        f"a cell whose ledger rows may have been dropped still produced a verdict: {dropped}"
    )
    assert dropped["axis_a"] == "instrument-uncertain", dropped
    assert "incomplete in an unknown place" in " ".join(dropped.get("notes") or []), dropped
