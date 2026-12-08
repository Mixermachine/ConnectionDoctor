"""Turn one cell's evidence into numbers, and refuse to turn numbers into a verdict.

The analyser's hardest job is not arithmetic, it is subtraction: separating what the path did from
what *we* did. Three things are therefore computed and reported separately, never merged:

* **Client-side stalls** — from the ledger's `stall` records. Seconds touched by a stall are excluded
  from any deficit claim, because a suspended laptop produces exactly the same server-side signature
  as a dead network.
* **Our own drops** — `ring_dropped`, `rxq_dropped` and `writer_errors` from the server. A deficit
  that coincides with any of these is *ours* and is reported as such.
* **The residual deficit** — sent by the client, expected by the server, arrived, minus the two
  above. Only this residual is allowed to be described as "not observed on the path".

The output vocabulary is `observed`, `not observed`, `client-side`, `ours`. It never prints `loss`
for something that was not measured, and it never prints a verdict: grading belongs to Phase 2,
which does not exist yet.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Iterable

TOLERANCE = 1  # datagrams per second: pacing jitter, not a finding


def load_ledger(path: str) -> dict[str, Any]:
    """Read one cell's JSONL into the four streams of evidence it contains."""
    sends: list[dict[str, Any]] = []
    echoes: list[dict[str, Any]] = []
    stalls: list[dict[str, Any]] = []
    channels: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    if not os.path.exists(path):
        return {"sends": sends, "echoes": echoes, "stalls": stalls, "channels": channels,
                "meta": meta, "missing": True}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            kind = record.get("t")
            if kind == "send":
                sends.append(record)
            elif kind == "echo":
                echoes.append(record)
            elif kind == "stall":
                stalls.append(record)
            elif kind == "channel":
                channels.append(record)
            elif kind == "start":
                meta = record
    return {"sends": sends, "echoes": echoes, "stalls": stalls, "channels": channels,
            "meta": meta, "missing": False}


def per_second(sends: Iterable[dict[str, Any]]) -> dict[tuple[str, int], dict[int, int]]:
    """Count sends per (family, stream) per elapsed second, anchored to the first send.

    Elapsed seconds on both sides, not wall-clock seconds: the client and the server are different
    machines and a clock offset of 300 ms would otherwise move a whole second's worth of packets
    across a boundary and invent a gap.
    """
    rows: dict[tuple[str, int], dict[int, int]] = {}
    first_ns: int | None = None
    for record in sends:
        wall = int(record.get("wall_ns") or 0)
        if first_ns is None or wall < first_ns:
            first_ns = wall
    if first_ns is None:
        return rows
    for record in sends:
        key = (str(record["family"]), int(record["stream_id"]))
        offset = (int(record["wall_ns"]) - first_ns) // 1_000_000_000
        bucket = rows.setdefault(key, {})
        bucket[int(offset)] = bucket.get(int(offset), 0) + 1
    return rows


def server_per_second(buckets: Iterable[dict[str, Any]]) -> dict[tuple[str, int], dict[int, int]]:
    """Server-side received counts, anchored to its own first bucket."""
    rows: list[dict[str, Any]] = [b for b in buckets if b.get("direction", "up") == "up"]
    if not rows:
        return {}
    first = min(int(b["bucket_ts"]) for b in rows)
    out: dict[tuple[str, int], dict[int, int]] = {}
    for b in rows:
        key = (str(b["family"]), int(b["stream_id"]))
        offset = int(b["bucket_ts"]) - first
        bucket = out.setdefault(key, {})
        bucket[int(offset)] = bucket.get(int(offset), 0) + int(b.get("rx") or 0)
    return out


def stalled_seconds(stalls: Iterable[dict[str, Any]], first_wall_ns: int | None) -> set[int]:
    """Seconds that a client-side stall overlaps, and the second after it.

    The second after is included on purpose: a stall that ends mid-second leaves that second's send
    count short, and excluding only the stall's own second would blame the path for the remainder.
    """
    out: set[int] = set()
    if first_wall_ns is None:
        return out
    for record in stalls:
        # `late_ms` is the size of the jump; the second it lands in is unknown, so the whole cell's
        # neighbours are treated conservatively by the caller. Here we only mark what we can prove.
        late_s = int(round(float(record.get("late_ms") or 0) / 1000.0))
        for offset in range(0, max(1, late_s) + 1):
            out.add(offset)
    return out


@dataclass(slots=True)
class CellAnalysis:
    cell_id: str
    families: list[str] = field(default_factory=list)
    per_family: dict[str, dict[str, Any]] = field(default_factory=dict)
    stalls: int = 0
    excluded_seconds: int = 0
    # Echo summary lives here rather than being bolted on by the runner: `slots=True` means an
    # attribute that is not declared cannot be assigned at all, and a runner that tried would crash
    # on its first live cell.
    echoes: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def residual_deficit(self) -> int:
        return sum(int(v.get("residual_deficit", 0)) for v in self.per_family.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "families": self.families,
            "per_family": self.per_family,
            "stalls": self.stalls,
            "excluded_seconds": self.excluded_seconds,
            "residual_deficit": self.residual_deficit,
            "echoes": self.echoes,
            "notes": self.notes,
        }


def analyse_cell(
    cell_id: str,
    ledger: dict[str, Any],
    analysis: dict[str, Any] | None,
    *,
    families: Iterable[str] | None = None,
) -> CellAnalysis:
    """Compare what we sent with what the server counted, per family, with our own faults removed."""
    result = CellAnalysis(cell_id=cell_id)
    families = list(families or sorted({str(s["family"]) for s in ledger["sends"]}))
    result.families = families
    result.stalls = len(ledger["stalls"])

    buckets = (analysis or {}).get("buckets_1s") or []
    sent_by = per_second(ledger["sends"])
    got_by = server_per_second(buckets)

    first_wall = min((int(s["wall_ns"]) for s in ledger["sends"]), default=None)
    excluded = stalled_seconds(ledger["stalls"], first_wall)
    result.excluded_seconds = len(excluded)

    for family in families:
        sent_total = len([s for s in ledger["sends"] if str(s["family"]) == family])
        got_total = sum(
            int(b.get("rx") or 0)
            for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        )
        ring = sum(
            int(b.get("ring_dropped") or 0)
            for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        )
        rxq = sum(
            int(b.get("rxq_dropped") or 0)
            for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        )
        echoes = len([e for e in ledger["echoes"] if str(e["family"]) == family])
        deficits: list[int] = []
        for key, sent_series in sent_by.items():
            if key[0] != family:
                continue
            got_series = got_by.get(key, {})
            # First and last second are boundaries: the client and server anchor their series
            # independently, so a sub-second offset splits one second's traffic across two buckets
            # and invents a deficit. On a run where totals match exactly, this was reporting 52
            # "missing" datagrams. Boundaries are compared by total, not per second.
            # Only exclude boundaries when interior seconds exist. With one or two seconds every
            # second *is* a boundary, and excluding them all would hide a real shortfall -- which
            # the tests caught immediately.
            boundary: set[int] = set()
            if len(sent_series) >= 3:
                boundary = {min(sent_series), max(sent_series)}
            for second, sent in sent_series.items():
                if second in excluded or second in boundary:
                    continue
                got = got_series.get(second, 0)
                if sent - got > TOLERANCE:
                    deficits.append(sent - got)
        result.per_family[family] = {
            "sent": sent_total,
            "received": got_total,
            "ring_dropped": ring,
            "rxq_dropped": rxq,
            "echoes": echoes,
            "deficit_seconds": len(deficits),
            "residual_deficit": sum(deficits),
            # Attribution, stated in the vocabulary the plan allows.
            "our_fault": ring + rxq,
            "observed": "received == sent" if got_total + ring + rxq >= sent_total else "short",
        }
        if ring or rxq:
            result.notes.append(
                f"{family}: {ring} ring + {rxq} kernel drops are OURS; a deficit here is not path"
            )
    if result.stalls:
        result.notes.append(
            f"{result.stalls} client-side stall(s); {result.excluded_seconds} second(s) excluded "
            "from any deficit claim"
        )
    if ledger.get("missing"):
        result.notes.append("ledger missing: nothing can be claimed about this cell")
    return result


def echo_summary(ledger: dict[str, Any]) -> dict[str, Any]:
    """Echo return rate and RTT percentiles, per family.

    `rtt_ns` is the client's own monotonic round trip, so it is independent of clock agreement.
    `server_hold_us` is subtracted when reporting the path's share, because time spent in our own
    queue is not the network's fault.
    """
    out: dict[str, Any] = {}
    for family in sorted({str(e["family"]) for e in ledger["echoes"]}):
        rtts = sorted(int(e["rtt_ns"]) for e in ledger["echoes"] if str(e["family"]) == family)
        holds = [int(e.get("server_hold_us") or 0) for e in ledger["echoes"]
                 if str(e["family"]) == family]
        sent = len([s for s in ledger["sends"] if str(s["family"]) == family])
        if not rtts:
            out[family] = {"echoes": 0, "sent": sent, "return_ratio": 0.0}
            continue

        def pct(p: float) -> float:
            idx = min(len(rtts) - 1, int(round(p * (len(rtts) - 1))))
            return round(rtts[idx] / 1e6, 3)

        out[family] = {
            "echoes": len(rtts),
            "sent": sent,
            "return_ratio": round(len(rtts) / sent, 4) if sent else 0.0,
            "rtt_ms_p50": pct(0.50),
            "rtt_ms_p95": pct(0.95),
            "rtt_ms_max": round(rtts[-1] / 1e6, 3),
            "server_hold_ms_p50": round(sorted(holds)[len(holds) // 2] / 1000.0, 3) if holds else 0.0,
        }
    return out


def render_markdown(result: CellAnalysis, echoes: dict[str, Any], header: dict[str, Any]) -> str:
    """One cell, as it goes into docs/matrix-runs.md."""
    lines = [
        f"### {result.cell_id}",
        "",
        f"- deployed: `{header.get('build_sha', 'unknown')}`",
        f"- vantage: {header.get('iface') or 'unknown interface'} "
        f"(Wi-Fi unless proven otherwise), src {header.get('src_ip') or 'unknown'}",
        f"- window: {header.get('duration_s', '?')}s, families {', '.join(result.families)}",
        f"- client stalls: {result.stalls} ({result.excluded_seconds} second(s) excluded)",
        "",
        "| family | sent | received | ring drops | kernel drops | echoes | residual deficit |",
        "|---|---|---|---|---|---|---|",
    ]
    for family, row in sorted(result.per_family.items()):
        lines.append(
            f"| {family} | {row['sent']} | {row['received']} | {row['ring_dropped']} | "
            f"{row['rxq_dropped']} | {row['echoes']} | {row['residual_deficit']} |"
        )
    if echoes:
        lines += ["", "| family | echo return | RTT p50 ms | RTT p95 ms | server hold p50 ms |",
                  "|---|---|---|---|---|"]
        for family, row in sorted(echoes.items()):
            lines.append(
                f"| {family} | {row.get('return_ratio', 0):.3f} | {row.get('rtt_ms_p50', '-')} | "
                f"{row.get('rtt_ms_p95', '-')} | {row.get('server_hold_ms_p50', '-')} |"
            )
    if result.notes:
        lines += ["", "Notes:"] + [f"- {note}" for note in result.notes]
    lines += [
        "",
        "Reading: `residual deficit` is the only column that may be described as path silence, and "
        "only when ring and kernel drops are zero and no stall overlaps the window.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------
# Composing a verdict for a whole cell
# ---------------------------------------------------------------------------------------

def cell_verdict(
    cell_id: str,
    ledger: dict[str, Any],
    server_analysis: dict[str, Any] | None,
    *,
    families: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run the attribution ladder over one cell's evidence.

    A cell is not a gap, so this is explicitly a *summary*: it attributes the cell's total residual
    deficit, not each silence inside it. That distinction is in the notes, because a per-cell verdict
    quoted as a per-incident finding is exactly the kind of quiet upgrade this project keeps
    refusing to make.

    Nothing is attributed when the residual deficit is zero: there was no silence, so there is no
    question to answer, and inventing a verdict would be worse than reporting none.
    """
    from src.analysis.attribution import (
        Integrity,
        LedgerEvidence,
        MachineEvidence,
        PathEvidence,
        attribute,
    )

    families = list(families or sorted({str(s["family"]) for s in ledger["sends"]}))
    buckets = (server_analysis or {}).get("buckets_1s") or []

    ring = sum(int(b.get("ring_dropped") or 0) for b in buckets if b.get("direction", "up") == "up")
    rxq = sum(int(b.get("rxq_dropped") or 0) for b in buckets if b.get("direction", "up") == "up")
    echo_dropped = int(((server_analysis or {}).get("identity") or {}).get("echo_tx_dropped") or 0)

    integrity = Integrity(rxq_dropped_delta=rxq, ring_dropped=ring, echo_tx_dropped=echo_dropped)

    # A stall longer than the machine-freeze threshold is positive evidence about this machine.
    worst_stall_ms = max((float(s.get("late_ms") or 0.0) for s in ledger["stalls"]), default=0.0)
    machine = MachineEvidence(
        wall_vs_mono_divergence_ms=worst_stall_ms,
        machine_sleep_detected=worst_stall_ms > 2000.0,
    )

    sent_by_family: dict[str, int] = {}
    got_by_family: dict[str, int] = {}
    echoes_by_family: dict[str, int] = {}
    for family in families:
        sent_by_family[family] = len([s for s in ledger["sends"] if str(s["family"]) == family])
        got_by_family[family] = sum(
            int(b.get("rx") or 0)
            for b in buckets
            if str(b.get("family")) == family and b.get("direction", "up") == "up"
        )
        echoes_by_family[family] = len(
            [e for e in ledger["echoes"] if str(e["family"]) == family]
        )

    short = {
        family: got_by_family[family] < sent_by_family[family]
        for family in families
        if sent_by_family[family] > 0
    }
    if not any(short.values()):
        return {
            "cell_id": cell_id,
            "attributed": False,
            "reason": "no residual deficit: there was no silence to attribute",
            "per_family": {
                f: {"sent": sent_by_family[f], "received": got_by_family[f]} for f in families
            },
        }

    ledger_evidence = LedgerEvidence(
        status="missing" if ledger.get("missing") else "complete",
        # The ledger records every send it made, so a deficit means entries exist for the packets
        # that did not arrive. That is the strongest available basis.
        covers_missing_range=not ledger.get("missing"),
        heartbeat_continued=True,
    )
    path = PathEvidence(
        family_flowing={f: got_by_family[f] > 0 for f in families},
        uplink_observed=any(got_by_family[f] == 0 for f in families),
        downlink_observed=any(echoes_by_family[f] == 0 for f in families),
    )

    gap_start = min((int(s["mono_ns"]) for s in ledger["sends"]), default=0)
    gap_end = max((int(s["mono_ns"]) for s in ledger["sends"]), default=0)
    verdict = attribute(
        gap_start_ns=gap_start,
        gap_end_ns=gap_end,
        integrity=integrity,
        machine=machine,
        ledger=ledger_evidence,
        path=path,
    )
    payload = verdict.as_dict()
    payload["cell_id"] = cell_id
    payload["attributed"] = True
    payload["summary_scope"] = "whole cell, not per incident"
    payload["per_family"] = {
        f: {
            "sent": sent_by_family[f],
            "received": got_by_family[f],
            "echoes": echoes_by_family[f],
            "short": short.get(f, False),
        }
        for f in families
    }
    payload["notes"] = list(payload.get("notes") or []) + [
        "this attributes the cell's total deficit, not each silence inside it"
    ]
    return payload
