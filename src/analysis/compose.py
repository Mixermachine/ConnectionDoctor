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
) -> dict[str, Any]:
    """The shared pipeline: counts -> integrity -> ladder -> composed five-field verdict."""
    families = list(families or sorted({str(s["family"]) for s in ledger.get("sends") or []}))
    buckets = [b for b in (server_analysis or {}).get("buckets_1s") or []]
    sent, received, echoes, short = _counts(ledger, buckets, families)

    if not any(short.values()):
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
    covers, hole_ms = _ledger_coverage(ledger)
    ledger_evidence = LedgerEvidence(
        status="missing" if missing_ledger else "complete",
        covers_missing_range=(not missing_ledger) and covers,
        heartbeat_continued=True,
    )
    path = PathEvidence(
        family_flowing={f: received[f] > 0 for f in families},
        uplink_observed=any(received[f] == 0 for f in families),
        downlink_observed=any(echoes[f] == 0 for f in families),
    )

    ladder = attribute(
        gap_start_ns=0,
        gap_end_ns=0,
        integrity=integrity,
        machine=machine,
        ledger=ledger_evidence,
        path=path,
    )

    legs = Legs(
        up="silent" if any(short.values()) else "unobserved",
        down="unobserved" if any(echoes[f] == 0 for f in families) else "flowing",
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
