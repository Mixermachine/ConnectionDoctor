"""One implementation of "compose a verdict from a cell's evidence", shared by matrix and agent.

The matrix harness and the client agent both need this, and two copies would drift in exactly the way
that matters: one would learn a new honesty rule and the other would not. So the composition lives
here, in `src/analysis`, and both callers delegate.

The output is deliberately a plain dict with a fixed shape, because it is serialised into run results
and into `state.json` and must stay stable across versions.
"""

from __future__ import annotations

from typing import Any, Iterable

from src.analysis.attribution import (
    Integrity,
    LedgerEvidence,
    MachineEvidence,
    PathEvidence,
    attribute,
)
from src.analysis.classify import Legs, ModeEvidence, classify
from src.analysis.loss import from_counts

FREEZE_MS = 2000.0


def _counts(
    ledger: dict[str, Any],
    buckets: list[dict[str, Any]],
    families: Iterable[str],
    window: tuple[int, int] | None = None,
    origins: tuple[int, int] | None = None,
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, bool]]:
    """Per-family counts, over the completed window when one is known.

    `short` MUST come from the same numbers as the arrival comparison. Computing it from raw totals
    while the arrival figure used whole seconds made a clean loopback cell report `not_arrived: 0`
    and `axis_a: path` in the same payload: two answers to one question, disagreeing.
    """
    sent: dict[str, int] = {}
    received: dict[str, int] = {}
    echoes: dict[str, int] = {}
    short: dict[str, bool] = {}
    for family in families:
        sends = [s for s in ledger.get("sends") or [] if str(s["family"]) == family]
        rows = [
            b for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        ]
        if window is not None:
            start_s, end_s = window
            client_origin, server_origin = origins or (0, 0)
            sends = [
                s for s in sends
                if start_s <= (int(s["wall_ns"]) - client_origin) // 1_000_000_000 < end_s
            ]
            rows = [
                b for b in rows
                if start_s
                <= (int(b["bucket_ts"]) * 1_000_000_000 - server_origin) // 1_000_000_000 < end_s
            ]
        sent[family] = len(sends)
        received[family] = sum(int(b.get("rx") or 0) for b in rows)
        echoes[family] = len(
            [e for e in ledger.get("echoes") or [] if str(e["family"]) == family]
        )
        if sent[family] > 0:
            short[family] = _is_short(
                sent=sent[family], received=received[family], window=window
            )
    return sent, received, echoes, short


def _is_short(*, sent: int, received: int, window: tuple[int, int] | None) -> bool:
    """Whether the deficit is big enough to be a silence, measured in TIME.

    A bare `received < sent` was a hair trigger: one packet short out of 23 800 on a 200 Hz dual-family
    cell -- a second-boundary artefact -- was reported as `axis_a: path` with `up: silent`. Any real run
    would eventually claim a path fault from a rounding difference.

    A deficit is graded with the threshold this project already uses for silences:
    `max(100 ms, 3 x the stream's spacing)`. One packet at 200 Hz is 5 ms and is not a finding; thirty
    packets at 50 Hz is 600 ms and is. No new number is introduced, and the comparison is in the unit
    the verdict is about -- time, not counts.
    """
    missing = sent - received
    if missing <= 0:
        return False
    if window is None:
        # No window means no rate to convert with; fall back to counts rather than invent a rate.
        return missing > 0
    seconds = max(1, window[1] - window[0])
    rate = sent / seconds
    if rate <= 0:
        return missing > 0
    spacing_ms = 1000.0 / rate
    deficit_ms = missing / rate * 1000.0
    return deficit_ms >= max(100.0, 3.0 * spacing_ms)


def analyze_cell_evidence(
    *,
    cell_id: str,
    ledger: dict[str, Any],
    server_analysis: dict[str, Any] | None,
    families: Iterable[str] | None = None,
    echo_throttled: int = 0,
    echo_dropped: int = 0,
    writer_dropped: int = 0,
) -> dict[str, Any]:
    """The shared pipeline: counts -> integrity -> ladder -> composed five-field verdict."""
    families = list(families or sorted({str(s["family"]) for s in ledger.get("sends") or []}))
    buckets = [b for b in (server_analysis or {}).get("buckets_1s") or []]
    origins = _origins(ledger, buckets)
    window = _window_offsets(buckets, families, origins)
    # Measured here, before the quiet-path short-circuit: a downlink silence has no count deficit and
    # no uplink silence, so the short-circuit would return "no residual deficit" and never look at it.
    down_silence_ms = _downlink_silence_ms(ledger)
    sent, received, echoes, short = _counts(ledger, buckets, families, window, origins)

    # A count deficit is not the only kind of silence. A client that stops sending for 5 s sends
    # everything it sent -- totals match exactly -- and the silence is visible only in TIME. So the
    # timeline is compared second by second, which is what separates "the path swallowed packets"
    # from "we stopped talking".
    client_silent, server_silent = _timeline_holes(ledger, buckets, families)

    # Loss with its basis: the ledger is the strongest available evidence, and a missing ledger must
    # never be promoted to a path claim.
    missing_ledger = bool(ledger.get("missing"))
    if missing_ledger:
        loss = None
    else:
        sends = ledger.get("sends") or []
        if window is None:
            loss = from_counts(expected=len(sends), received=sum(received.values()))
        else:
            start_s, end_s = window
            client_origin, server_origin = origins
            in_window = [
                s for s in sends
                if start_s <= (int(s["wall_ns"]) - client_origin) // 1_000_000_000 < end_s
            ]
            received_window = sum(
                int(b.get("rx") or 0)
                for b in buckets
                if str(b.get("direction")) == "up"
                and start_s
                <= (int(b["bucket_ts"]) * 1_000_000_000 - server_origin) // 1_000_000_000 < end_s
            )
            loss = from_counts(
                expected=len(in_window),
                received=received_window,
                notes=[
                    f"compared over {end_s - start_s} completed second(s) of server evidence; "
                    f"{len(sends) - len(in_window)} send(s) outside that window were excluded, "
                    "not counted as missing"
                ],
            )

    if (not any(short.values()) and not client_silent and not server_silent
            and not down_silence_ms):
        return {
            "cell_id": cell_id,
            "attributed": False,
            "reason": "no residual deficit: there was no silence to attribute",
            "per_family": {f: {"sent": sent[f], "received": received[f], "echoes": echoes[f]}
                           for f in families},
            "arrival": _arrival_dict(loss),
            "notes": [],
        }

    # Integrity is per SECOND, not per run. Summing our drops across the whole run let one ring
    # overflow in second 2 veto a real path fault in second 18 -- sixteen seconds and no causal
    # connection between them. The veto still applies where it is needed: a drop in a second that is
    # itself short of what the client sent.
    ring, rxq = _drops_where_it_matters(buckets, ledger, families)
    integrity = Integrity(
        rxq_dropped_delta=rxq, ring_dropped=ring, writer_dropped=writer_dropped
    )

    worst_stall_ms = _worst_stall_in_affected_seconds(ledger, buckets, families)
    machine = MachineEvidence(
        wall_vs_mono_divergence_ms=worst_stall_ms,
        machine_sleep_detected=worst_stall_ms > FREEZE_MS,
    )

    # Loss with its basis: the ledger is the strongest available evidence, and a missing ledger must
    # never be promoted to a path claim.
    missing_ledger = bool(ledger.get("missing"))
    # Counts only. The buckets carry how many arrived, not which ones, and set arithmetic against
    # invented sequence numbers reported 50 % "not arrived" for a run where everything arrived.
    #
    # And only over seconds the server actually finished. The final bucket is fetched mid-second, so
    # comparing a whole run's sends against a partial last second reported 15 % "not arrived" on
    # LOOPBACK, where nothing was missing. Sends outside the completed window are reported as
    # excluded, because they were not observed to be missing -- they were never looked for.
    # Does the ledger actually cover the missing range? That is NOT the same as "the ledger exists".
    # A client that stopped sending for 3 s has a perfectly valid ledger with a hole in it, and
    # calling that `path` would blame the network for our own silence -- the exact error the gate is
    # built to catch. The hole is detectable: sends are paced, so a gap in send timestamps means the
    # client was not sending.
    # A ledger that never recorded its closure cannot support a path claim: the sender may have died
    # mid-window, and an unclosed ledger proves nothing either way.
    unclosed = not ledger.get("closed", False)
    covers, hole_ms = _ledger_coverage(ledger)
    # A hole in our own send timeline is decisive: the client was not transmitting, so the silence
    # is ours regardless of what the totals say.
    if client_silent:
        covers = False
    ledger_evidence = LedgerEvidence(
        status="missing" if missing_ledger else ("unclosed" if unclosed else "complete"),
        covers_missing_range=(not missing_ledger) and (not unclosed) and covers,
        heartbeat_continued=True,
    )
    # If the server throttled or dropped its own replies, the client's missing echoes prove nothing
    # about the downlink. Reporting `downlink-silent` here would blame the path for our own ceiling --
    # which is exactly the false finding the shared echo bucket produced once already.
    downlink_unobservable = echo_throttled > 0 or echo_dropped > 0
    path = PathEvidence(
        family_impaired=_family_impairment(buckets, families),
        family_flowing={f: received[f] > 0 for f in families},
        uplink_observed=any(received[f] == 0 for f in families),
        downlink_observed=(
            None if downlink_unobservable
            else (any(echoes[f] == 0 for f in families) or bool(down_silence_ms))
        ),
    )

    ladder = attribute(
        gap_start_ns=0,
        gap_end_ns=0,
        integrity=integrity,
        machine=machine,
        ledger=ledger_evidence,
        path=path,
    )

    # The downlink leg must agree with echo_health. Reporting `down: flowing` while the server
    # throttled its own replies is the same false confidence in the other direction: the replies that
    # arrived do not prove the ones we suppressed were unnecessary.
    # A downlink silence is the same kind of object as an uplink one: an observed absence in TIME.
    # `echoes[f] == 0` is a whole-run test, so replies that stopped eight seconds into a twenty-second
    # run were reported as `flowing` -- the half-open case the owner actually experiences.
    if downlink_unobservable:
        down_leg = "unobserved"
    elif any(echoes[f] == 0 for f in families):
        down_leg = "unobserved"
    elif down_silence_ms:
        down_leg = "silent"
    else:
        down_leg = "flowing"
    # `up` could previously only be "silent" or "unobserved", so a run where every send arrived was
    # reported as `up: unobserved`. That is honest about the absence of a fault and dishonest about the
    # presence of a measurement -- and it produced "unobserved leg(s): up, down" for runs where the
    # uplink demonstrably flowed.
    if any(short.values()):
        up_leg = "silent"
    elif any(received[f] > 0 for f in families):
        up_leg = "flowing"
    else:
        up_leg = "unobserved"
    legs = Legs(
        up=up_leg,
        down=down_leg,
    )
    final = classify(
        axis_a=ladder.axis_a,
        axis_b=ladder.axis_b,
        axis_c=ladder.axis_c,
        legs=legs,
        scope=ladder.scope,
        evidence=ModeEvidence(),
        notes=list(ladder.notes),
    )

    payload = final.as_dict()
    payload["cell_id"] = cell_id
    # `attributed` means "the instrument reached a finding". An integrity veto reaches the opposite of
    # a finding, so it must not be reported as one -- the veto already fired above and the flag has to
    # agree with the axis, or the payload says "uncertain" and "attributed" in the same breath.
    payload["attributed"] = final.axis_a != "instrument-uncertain"
    payload["summary_scope"] = "whole cell, not per incident"
    payload["per_family"] = {
        f: {
            "sent": sent[f],
            "received": received[f],
            "echoes": echoes[f],
            "short": short.get(f, False),
        }
        for f in families
    }
    if loss is not None:
        # Neutral naming on purpose. The module is called `loss`, but a verdict payload that prints
        # "loss" invites it to be quoted for something that was only inferred. `not_arrived` is what
        # was actually observed, and the basis says how strongly.
        payload["arrival"] = _arrival_dict(loss)
    if downlink_unobservable:
        payload["notes"] = list(payload.get("notes") or []) + [
            f"the server throttled or dropped {echo_throttled + echo_dropped} of its own replies: "
            "the downlink is unobserved, not silent"
        ]
    payload["echo_health"] = {
        "throttled": echo_throttled,
        "dropped": echo_dropped,
        "downlink_observable": not downlink_unobservable,
    }
    payload["timeline"] = {
        "client_silent_seconds": client_silent,
        "server_silent_seconds": server_silent,
        "note": "seconds are aligned by elapsed time on each side, not by wall clock",
    }
    if down_silence_ms:
        payload["notes"] = list(payload.get("notes") or []) + [
            f"the reply stream stopped for {down_silence_ms:.0f} ms while sends continued: the "
            "downlink was silent in that window"
        ]
    if hole_ms:
        payload["notes"] = list(payload.get("notes") or []) + [
            f"the send ledger has a {hole_ms:.0f} ms hole: the client was not sending for part of "
            "the window, so that silence is ours"
        ]
    payload["notes"] = list(payload.get("notes") or []) + [
        "this attributes the run's total deficit, not each silence inside it"
    ]
    return payload


def _ledger_coverage(ledger: dict[str, Any], *, hole_threshold_ms: float | None = None) -> tuple[bool, float]:
    """Whether the ledger shows continuous sending, and the largest hole in it.

    Uses `mono_ns` (present on every send record) rather than wall time, so a clock step cannot
    manufacture or hide a hole.
    """
    stamps: list[int] = []
    for record in ledger.get("sends") or []:
        mono = record.get("mono_ns")
        if mono is None:
            continue
        stamps.append(int(mono))
    if len(stamps) < 2:
        return True, 0.0
    stamps.sort()
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    hole_ns = max(gaps)
    hole_ms = hole_ns / 1e6
    if hole_threshold_ms is None:
        # The threshold must scale with the cadence. A fixed 250 ms flagged every interval of a 1 Hz
        # soak cell as a hole, which turned a clean run into `client-send-stall`. Same rule as the
        # stall watchdog and the clock module: three times the normal spacing, never below 250 ms.
        typical_ms = sorted(gaps)[len(gaps) // 2] / 1e6
        hole_threshold_ms = max(250.0, 3.0 * typical_ms)
    return hole_ms <= hole_threshold_ms, hole_ms


def _timeline_holes(
    ledger: dict[str, Any], buckets: list[dict[str, Any]], families: list[str]
) -> tuple[int, int]:
    """Count seconds where the client was silent, and where the server was silent despite sends.

    Alignment is by elapsed time on each side -- first send, first bucket -- because the two machines
    are different clocks and a sub-second offset would otherwise move packets across a boundary and
    invent a hole. Boundary seconds are excluded for the same reason.
    """
    sends_by_family: dict[str, dict[int, int]] = {}
    for family in families:
        stamps = sorted(
            int(s["mono_ns"]) for s in ledger.get("sends") or []
            if str(s["family"]) == family and s.get("mono_ns") is not None
        )
        if not stamps:
            continue
        origin = stamps[0]
        per_second: dict[int, int] = {}
        for stamp in stamps:
            second = (stamp - origin) // 1_000_000_000
            per_second[second] = per_second.get(second, 0) + 1
        sends_by_family[family] = per_second

    received_by_family: dict[str, dict[int, int]] = {}
    for family in families:
        rows = [
            b for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        ]
        if not rows:
            continue
        origin = min(int(b["bucket_ts"]) for b in rows)
        per_second = {}
        for bucket in rows:
            second = int(bucket["bucket_ts"]) - origin
            per_second[second] = per_second.get(second, 0) + int(bucket.get("rx") or 0)
        received_by_family[family] = per_second

    client_silent = 0
    server_silent = 0
    for family, sends in sends_by_family.items():
        received = received_by_family.get(family, {})
        span = range(1, max(sends) if sends else 0)  # interior seconds only
        for second in span:
            sent_here = sends.get(second, 0)
            if sent_here == 0:
                # We were not sending. That silence is ours whether or not the server has a row for
                # it -- nothing was sent, so nothing can have been lost.
                client_silent += 1
                continue
            # We sent, and there is no bucket at all: UNOBSERVED, not silent. Our writer drops rows
            # when its queue fills, so a hole in the bucket table is missing evidence. Reading it as
            # "the server received nothing" blamed the path for our own storage -- with
            # `is_network_claim: True` on a run whose sent and received counts matched exactly.
            if second not in received:
                continue
            if received[second] == 0:
                server_silent += 1
    return client_silent, server_silent


def _completed_window(
    buckets: list[dict[str, Any]], families: list[str]
) -> tuple[int, int] | None:
    """The span of whole seconds the server finished, or None when there is too little to justify it.

    The last bucket is fetched mid-second and is therefore partial. Comparing a run's sends against
    it invents non-arrival. The same rule as the analyser's boundary handling: do not carve up a
    window shorter than three seconds.
    """
    seconds = sorted(
        {
            int(b["bucket_ts"])
            for b in buckets
            if str(b.get("direction")) == "up" and b.get("family") in families
        }
    )
    if len(seconds) < 3:
        return None
    contiguous = [seconds[0]]
    for sec in seconds[1:]:
        if sec != contiguous[-1] + 1:
            break
        contiguous.append(sec)
    if len(contiguous) < 3:
        return None
    return contiguous[0], contiguous[-1]


def _arrival_dict(loss: Any) -> dict[str, Any]:
    """One shape for arrival, wherever it is reported.

    Neutral naming on purpose: `not_arrived` is what was observed, and the basis says how strongly.
    """
    if loss is None:
        return {"basis": "unobserved", "observed": False,
                "notes": ["no ledger, so arrival cannot be compared"]}
    detail = loss.as_dict()
    return {
        "basis": detail["basis"],
        "observed": detail["observed"],
        "expected": detail["expected"],
        "received": detail["received"],
        "not_arrived": detail["lost"],
        "late": detail["late"],
        "fraction_not_arrived": detail["loss_fraction"],
        "late_by_buffer": detail["late_by_buffer"],
        "notes": detail["notes"],
    }


def _family_impairment(
    buckets: list[dict[str, Any]], families: list[str]
) -> dict[str, bool]:
    """Which families recorded zero in a second while another family recorded something.

    This is the differential the whole instrument is built on, and it has to be measured per second:
    a family that goes quiet for two seconds inside a flowing run looks perfectly healthy by totals.
    The rule needs no expected-rate threshold, which is why it can be trusted: it compares the two
    families against each other in the same second, and if the client stopped sending, every family
    is zero and nobody is flagged.
    """
    per_second: dict[int, dict[str, int]] = {}
    for bucket in buckets:
        if str(bucket.get("direction", "up")) != "up":
            continue
        family = str(bucket.get("family"))
        if family not in families:
            continue
        second = int(bucket.get("bucket_ts") or 0)
        per_second.setdefault(second, {})[family] = int(bucket.get("rx") or 0)

    impaired = {family: False for family in families}
    for counts in per_second.values():
        others_flowed = any(value > 0 for value in counts.values())
        if not others_flowed:
            continue
        for family, value in counts.items():
            if value == 0:
                impaired[family] = True
    return impaired


def _downlink_silence_ms(ledger: dict[str, Any]) -> float:
    """The longest gap in reply arrivals, in ms, using the same rule as every other silence.

    Threshold: `max(100 ms, 3 x the median reply spacing)`. It is the rule the gap module already
    uses, applied to echoes instead of sends -- so a 1 Hz echo stream and a 50 Hz one are not judged by
    the same millisecond count, and no new number had to be invented.

    Returns 0.0 when there is not enough evidence to call anything a silence: fewer than two replies
    means no interval exists, and reporting one would be an observation that was not made.
    """
    stamps = sorted(
        int(e["mono_ns"]) for e in ledger.get("echoes") or [] if e.get("mono_ns") is not None
    )
    sends = sorted(
        int(s["mono_ns"]) for s in ledger.get("sends") or [] if s.get("mono_ns") is not None
    )
    if len(stamps) < 2:
        return 0.0
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    # The tail counts: replies that stop never produce a "next reply", so the silence between the last
    # reply and the last send is the one that matters most, and it is invisible without this line.
    if sends and sends[-1] > stamps[-1]:
        gaps.append(sends[-1] - stamps[-1])
    longest = max(gaps)
    typical = sorted(gaps)[len(gaps) // 2]
    threshold = max(100_000_000, 3 * typical)
    # A second floor, and it is a deliberate choice rather than a hidden constant: the VERDICT grades
    # the symptom the owner reports -- a call that stops -- and that is measured in seconds. A 100 ms
    # hole in the reply stream is jitter (it is in jitter_ms, max_gap_ms and the gap list), and on a
    # real dual-family meeting cell a single 100.9 ms scheduling hiccup was enough to produce
    # `axis_a: path` on a run whose sent and received counts matched exactly.
    if longest <= max(threshold, 1_000_000_000):
        return 0.0
    return round(longest / 1e6, 1)


def _shortfall_offsets(
    buckets: list[dict[str, Any]], ledger: dict[str, Any], families: list[str]
) -> set[tuple[str, int]] | None:
    """(family, elapsed second) pairs where the server received fewer than the client sent.

    Returns None when the shortfall cannot be localised -- no ledger, an unclosed ledger, no sends --
    because then a drop or a freeze cannot be attributed to a second at all, and the conservative
    whole-run answer has to stand.
    """
    sends = [
        s for s in ledger.get("sends") or []
        if s.get("wall_ns") is not None and str(s.get("family")) in families
    ]
    up_buckets = [b for b in buckets if str(b.get("direction", "up")) == "up"]
    if not sends or not ledger.get("closed", False) or ledger.get("missing") or not up_buckets:
        return None

    client_origin = min(int(send["wall_ns"]) for send in sends)
    server_origin = min(int(b.get("bucket_ts") or 0) for b in up_buckets) * 1_000_000_000

    sent_per_second: dict[tuple[str, int], int] = {}
    for send in sends:
        offset = (int(send["wall_ns"]) - client_origin) // 1_000_000_000
        key = (str(send["family"]), int(offset))
        sent_per_second[key] = sent_per_second.get(key, 0) + 1

    affected: set[tuple[str, int]] = set()
    for bucket in up_buckets:
        offset = (int(bucket.get("bucket_ts") or 0) * 1_000_000_000 - server_origin) // 1_000_000_000
        key = (str(bucket.get("family")), int(offset))
        if sent_per_second.get(key, 0) > int(bucket.get("rx") or 0):
            affected.add(key)
    return affected


def _drops_where_it_matters(
    buckets: list[dict[str, Any]], ledger: dict[str, Any], families: list[str]
) -> tuple[int, int]:
    """Our own drops, counted only in the seconds that are short of what the client sent."""
    def totals(key: str) -> int:
        return sum(int(b.get(key) or 0) for b in buckets if str(b.get("direction", "up")) == "up")

    affected = _shortfall_offsets(buckets, ledger, families)
    if affected is None:
        return totals("ring_dropped"), totals("rxq_dropped")
    if not buckets:
        return 0, 0

    up_buckets = [b for b in buckets if str(b.get("direction", "up")) == "up"]
    server_origin = min(int(b.get("bucket_ts") or 0) for b in up_buckets) * 1_000_000_000
    ring = rxq = 0
    for bucket in up_buckets:
        offset = (int(bucket.get("bucket_ts") or 0) * 1_000_000_000 - server_origin) // 1_000_000_000
        if (str(bucket.get("family")), int(offset)) in affected:
            ring += int(bucket.get("ring_dropped") or 0)
            rxq += int(bucket.get("rxq_dropped") or 0)
    return ring, rxq


def _worst_stall_in_affected_seconds(
    ledger: dict[str, Any], buckets: list[dict[str, Any]], families: list[str]
) -> float:
    """The longest machine stall that OVERLAPS a second which is short of what the client sent.

    The maximum over the whole run let a 2.5 s freeze in second 2 explain a path blackout in second 18
    -- the freeze had already happened, the ledger was intact afterwards, and the later silence was
    somebody else's. A freeze is localised to its own span, in the client's monotonic clock, and only
    counted where it could actually account for a missing second.
    """
    stalls = ledger.get("stalls") or []
    if not stalls:
        return 0.0
    worst_all = max(float(s.get("late_ms") or 0.0) for s in stalls)

    affected = _shortfall_offsets(buckets, ledger, families)
    sends = [int(s["mono_ns"]) for s in ledger.get("sends") or [] if s.get("mono_ns") is not None]
    if affected is None or not sends:
        # Cannot localise: the whole-run answer is the conservative one.
        return worst_all

    client_origin = min(sends)
    offsets = {offset for _family, offset in affected}
    worst = 0.0
    for stall in stalls:
        mono = stall.get("mono_ns")
        if mono is None:
            return worst_all
        end_s = (int(mono) - client_origin) / 1_000_000_000
        start_s = end_s - float(stall.get("late_ms") or 0.0) / 1000.0
        span = range(int(start_s // 1), int(end_s // 1) + 1)
        if any(offset in offsets for offset in span):
            worst = max(worst, float(stall.get("late_ms") or 0.0))
    return worst


def _origins(ledger: dict[str, Any], buckets: list[dict[str, Any]]) -> tuple[int, int]:
    """The first send and the first bucket, in nanoseconds.

    Both sides are compared by ELAPSED time from their own first observation. The client and the server
    are different machines with different clocks; a wall-clock comparison put sends outside the server's
    window whenever the two drifted a second apart, and the arrival comparison then silently compared
    windows that did not overlap.
    """
    sends = [int(s["wall_ns"]) for s in ledger.get("sends") or [] if s.get("wall_ns") is not None]
    stamps = [
        int(b["bucket_ts"]) * 1_000_000_000
        for b in buckets
        if b.get("bucket_ts") is not None
    ]
    return (min(sends) if sends else 0, min(stamps) if stamps else 0)


def _window_offsets(
    buckets: list[dict[str, Any]], families: list[str], origins: tuple[int, int]
) -> tuple[int, int] | None:
    """The comparison window, in elapsed seconds, with BOTH edges excluded on BOTH sides.

    The two sides measure time differently: buckets are server wall-clock seconds, sends are stamped by
    the client, and the first send sits a fraction of a second inside the first bucket. Comparing
    "sends in [0, n)" against "buckets 0..n-1" then shows a deficit of rate x that fraction -- on a real
    engine run it was 8 packets out of 300, reported as a shortfall on a link that delivered everything.

    Excluding the first and last second from each side removes the disagreement instead of estimating
    it: each side discards its own edges, and no clock offset has to be guessed. A silence at the very
    start or end of a run is then not counted -- a real cost, and the reason the gap list, not this
    window, is the authority on individual silences.
    """
    completed = _completed_window(buckets, families)
    if completed is None:
        return None
    server_origin_ns = origins[1]
    last_ns = int(completed[1]) * 1_000_000_000
    span = int((last_ns - server_origin_ns) // 1_000_000_000)
    if span < 4:
        return None  # too short to give away two seconds and still say anything
    return (1, span)
