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
from src.analysis.loss import from_ledger

FREEZE_MS = 2000.0


def _counts(
    ledger: dict[str, Any], buckets: list[dict[str, Any]], families: Iterable[str]
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, bool]]:
    sent: dict[str, int] = {}
    received: dict[str, int] = {}
    echoes: dict[str, int] = {}
    short: dict[str, bool] = {}
    for family in families:
        sent[family] = len([s for s in ledger.get("sends") or [] if str(s["family"]) == family])
        received[family] = sum(
            int(b.get("rx") or 0)
            for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        )
        echoes[family] = len(
            [e for e in ledger.get("echoes") or [] if str(e["family"]) == family]
        )
        if sent[family] > 0:
            short[family] = received[family] < sent[family]
    return sent, received, echoes, short


def analyze_cell_evidence(
    *,
    cell_id: str,
    ledger: dict[str, Any],
    server_analysis: dict[str, Any] | None,
    families: Iterable[str] | None = None,
    echo_throttled: int = 0,
    echo_dropped: int = 0,
) -> dict[str, Any]:
    """The shared pipeline: counts -> integrity -> ladder -> composed five-field verdict."""
    families = list(families or sorted({str(s["family"]) for s in ledger.get("sends") or []}))
    buckets = [b for b in (server_analysis or {}).get("buckets_1s") or []]
    sent, received, echoes, short = _counts(ledger, buckets, families)

    # A count deficit is not the only kind of silence. A client that stops sending for 5 s sends
    # everything it sent -- totals match exactly -- and the silence is visible only in TIME. So the
    # timeline is compared second by second, which is what separates "the path swallowed packets"
    # from "we stopped talking".
    client_silent, server_silent = _timeline_holes(ledger, buckets, families)

    if not any(short.values()) and not client_silent and not server_silent:
        return {
            "cell_id": cell_id,
            "attributed": False,
            "reason": "no residual deficit: there was no silence to attribute",
            "per_family": {f: {"sent": sent[f], "received": received[f], "echoes": echoes[f]}
                           for f in families},
            "notes": [],
        }

    ring = sum(int(b.get("ring_dropped") or 0) for b in buckets if b.get("direction", "up") == "up")
    rxq = sum(int(b.get("rxq_dropped") or 0) for b in buckets if b.get("direction", "up") == "up")
    integrity = Integrity(rxq_dropped_delta=rxq, ring_dropped=ring)

    worst_stall_ms = max(
        (float(s.get("late_ms") or 0.0) for s in ledger.get("stalls") or []), default=0.0
    )
    machine = MachineEvidence(
        wall_vs_mono_divergence_ms=worst_stall_ms,
        machine_sleep_detected=worst_stall_ms > FREEZE_MS,
    )

    # Loss with its basis: the ledger is the strongest available evidence, and a missing ledger must
    # never be promoted to a path claim.
    missing_ledger = bool(ledger.get("missing"))
    sent_seqs = [int(s["seq"]) for s in ledger.get("sends") or []]
    received_seqs = _received_seqs(buckets, families)
    loss = (
        from_ledger(sent_seqs=sent_seqs, arrived_seqs=received_seqs)
        if not missing_ledger
        else None
    )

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
        family_flowing={f: received[f] > 0 for f in families},
        uplink_observed=any(received[f] == 0 for f in families),
        downlink_observed=(
            None if downlink_unobservable else any(echoes[f] == 0 for f in families)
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
    if downlink_unobservable:
        down_leg = "unobserved"
    elif any(echoes[f] == 0 for f in families):
        down_leg = "unobserved"
    else:
        down_leg = "flowing"
    legs = Legs(
        up="silent" if any(short.values()) else "unobserved",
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
    payload["attributed"] = True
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
        detail = loss.as_dict()
        payload["arrival"] = {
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
    if hole_ms:
        payload["notes"] = list(payload.get("notes") or []) + [
            f"the send ledger has a {hole_ms:.0f} ms hole: the client was not sending for part of "
            "the window, so that silence is ours"
        ]
    payload["notes"] = list(payload.get("notes") or []) + [
        "this attributes the run's total deficit, not each silence inside it"
    ]
    return payload


def _ledger_coverage(ledger: dict[str, Any], *, hole_threshold_ms: float = 250.0) -> tuple[bool, float]:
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
    hole_ns = max(b - a for a, b in zip(stamps, stamps[1:]))
    hole_ms = hole_ns / 1e6
    return hole_ms <= hole_threshold_ms, hole_ms


def _received_seqs(buckets: list[dict[str, Any]], families: list[str]) -> list[int]:
    """Sequence numbers the server is known to have accepted, per family, from the buckets.

    Buckets carry counts rather than sequence numbers, so this is a count-preserving stand-in: it
    returns as many synthetic sequence numbers as were received. It is enough for a loss fraction and
    is deliberately not used for gap detection, which needs real sequence numbers from the ledger.
    """
    total = sum(
        int(b.get("rx") or 0)
        for b in buckets
        if b.get("direction", "up") == "up" and str(b.get("family")) in families
    )
    return list(range(1, total + 1))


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
            got_here = received.get(second, 0)
            if sent_here == 0 and got_here == 0:
                client_silent += 1
            elif sent_here > 0 and got_here == 0:
                server_silent += 1
    return client_silent, server_silent
