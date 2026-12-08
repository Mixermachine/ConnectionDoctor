"""Per-mode dashboard composition (plan §4.10, Phase 5b).

The rule that shapes this module: **a mode that was off, or that produced nothing, renders as
`not measured` -- never as a green tick and never as zero.** A zero is a measurement; an absent mode is
not. Collapsing the two is how a diagnostic tool reports "your video is fine" about a call it never
watched.

So every card answers three questions separately, and the caller can tell them apart:

* was the mode **granted** for this session?
* did a **stream** exist for it?
* did anything **arrive** on that stream?

`measured` is true only when all three hold. The reason string says which one failed, because
"not measured" without a cause is not actionable.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

MARKER_PROVISIONAL = "PROVISIONAL"
MARKER_INSTRUMENT = "INSTRUMENT-UNCERTAIN"
MARKER_HOLD = "server_hold_high"
MARKER_UNRECONCILED = "ledger: unreconciled"


def _as_list(raw: Any) -> list[str]:
    """Parse a stored list column, and return [] for anything that is not a list.

    A row written by an older build can hold a bare string or a number. Guessing would put a card on
    the page for a mode that may not exist, so an unparseable column yields nothing.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if isinstance(raw, (list, tuple)):
        return [str(name) for name in raw]
    return []


def _modes_of(session: dict[str, Any]) -> list[str]:
    return _as_list(session.get("modes"))


def _families_of(stream: dict[str, Any]) -> list[str]:
    return _as_list(stream.get("families"))


def _per_family(buckets: Iterable[dict[str, Any]], families: Iterable[str]) -> dict[str, Any]:
    """Per-family totals. `None` where the server recorded nothing, never 0."""
    out: dict[str, Any] = {}
    for family in families:
        rows = [b for b in buckets if str(b.get("family")) == family]
        if not rows:
            out[family] = {
                "rx": None, "expected": None, "not_arrived": None,
                "jitter_p50_ms": None, "max_gap_ms": None,
            }
            continue
        rx = sum(int(b.get("rx") or 0) for b in rows)
        expected = sum(int(b.get("expected") or 0) for b in rows)
        jitter = [float(b["jitter_p50_ms"]) for b in rows if b.get("jitter_p50_ms") is not None]
        gaps = [float(b["max_gap_ms"]) for b in rows if b.get("max_gap_ms") is not None]
        out[family] = {
            "rx": rx,
            "expected": expected if any(int(b.get("expected") or 0) for b in rows) else None,
            "not_arrived": max(0, expected - rx) if expected else None,
            "jitter_p50_ms": round(sum(jitter) / len(jitter), 3) if jitter else None,
            "max_gap_ms": max(gaps) if gaps else None,
        }
    return out


def _echo(buckets: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    rows = list(buckets)
    sent = sum(int(b.get("echo_sent") or 0) for b in rows)
    if not sent:
        return None
    coverage = [float(b["echo_coverage_pct"]) for b in rows
                if b.get("echo_coverage_pct") is not None]
    throttled = sum(int(b.get("echo_throttled") or 0) for b in rows)
    dropped = sum(int(b.get("echo_tx_dropped") or 0) for b in rows)
    return {
        "sent": sent,
        "coverage_pct": round(sum(coverage) / len(coverage), 2) if coverage else None,
        "throttled": throttled,
        "dropped": dropped,
        # A suppressed reply is not evidence about the downlink, and the card says so.
        "downlink_observable": throttled == 0 and dropped == 0,
    }


def build_mode_cards(
    *,
    session: dict[str, Any],
    streams: Iterable[dict[str, Any]],
    buckets: Iterable[dict[str, Any]],
    gaps: Iterable[dict[str, Any]],
    ledger_segments: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """One card per granted mode, plus a card for any stream whose mode was not granted.

    That second case matters: a stream arriving for an ungranted mode means the grant and the
    measurement disagree, which is exactly the sort of thing an operator must be told about rather
    than shown a tidy page.
    """
    stream_list = list(streams)
    bucket_list = list(buckets)
    gap_list = list(gaps)
    granted = _modes_of(session)

    streams_by_mode: dict[str, list[dict[str, Any]]] = {}
    for stream in stream_list:
        streams_by_mode.setdefault(str(stream.get("mode_name")), []).append(stream)

    names = list(granted)
    for name in streams_by_mode:
        if name not in names:
            names.append(name)

    segments = list(ledger_segments)
    unclosed = [s for s in segments if not s.get("closed")]

    cards = []
    for name in names:
        mode_streams = streams_by_mode.get(name, [])
        stream_ids = {int(s["stream_id"]) for s in mode_streams}
        mode_buckets = [b for b in bucket_list if int(b.get("stream_id") or 0) in stream_ids]
        families: list[str] = []
        for stream in mode_streams:
            for family in _families_of(stream):
                if family not in families:
                    families.append(family)

        arrived = any(int(b.get("rx") or 0) > 0 for b in mode_buckets)
        measured = bool(mode_streams) and bool(mode_buckets) and arrived

        if name not in granted:
            reason = "a stream was opened for a mode this session was not granted"
        elif not mode_streams:
            reason = "granted, but no stream was opened"
        elif not mode_buckets:
            reason = "stream opened, nothing was recorded"
        elif not arrived:
            reason = "stream opened, nothing arrived"
        else:
            reason = None

        markers: list[str] = []
        if any(int(b.get("ring_dropped") or 0) or int(b.get("rxq_dropped") or 0)
               for b in mode_buckets):
            markers.append(MARKER_INSTRUMENT)
        if any(int(b.get("server_hold_high") or 0) for b in mode_buckets):
            markers.append(MARKER_HOLD)
        if any(int(g.get("session_id") or 0) for g in gap_list) and unclosed:
            markers.append(MARKER_UNRECONCILED)
        if measured and str(session.get("state")) == "active":
            markers.append(MARKER_PROVISIONAL)

        mode_gaps = [g for g in gap_list if int(g.get("stream_id") or 0) in stream_ids]
        # Zero gaps and "no gap was ever recorded" are different answers. Nothing in the ingest path
        # writes `gap_events` yet, so for every real session the table is empty -- and reporting
        # `0 gaps` would claim a clean run we never looked for. Any row at all proves the recorder was
        # active, so only then may a per-mode zero be stated.
        if mode_gaps:
            gap_count: int | None = len(mode_gaps)
            gap_reason = None
        elif gap_list:
            gap_count, gap_reason = 0, None
        else:
            gap_count = None
            gap_reason = ("no gap rows were recorded for this session: absence of gaps is not "
                          "observed")
        cards.append(
            {
                "mode": name,
                "granted": name in granted,
                "measured": measured,
                "not_measured_reason": reason,
                "streams": [
                    {
                        "stream_id": int(s["stream_id"]),
                        "families": _families_of(s),
                        "echo_policy": s.get("echo_policy"),
                        "rate_hz": s.get("rate_hz"),
                    }
                    for s in mode_streams
                ],
                "families": _per_family(mode_buckets, families),
                "echo": _echo(mode_buckets),
                "gaps": {
                    "count": gap_count,
                    "reason": gap_reason,
                    "attributed": {
                        str(g.get("attribution") or "unattributed"): sum(
                            1 for x in mode_gaps
                            if str(x.get("attribution") or "unattributed")
                            == str(g.get("attribution") or "unattributed")
                        )
                        for g in mode_gaps
                    },
                },
                "markers": markers,
            }
        )

    return {
        "session_id": session.get("session_id"),
        "modes_granted": granted,
        "modes_measured": [c["mode"] for c in cards if c["measured"]],
        "modes_not_measured": [
            {"mode": c["mode"], "reason": c["not_measured_reason"]}
            for c in cards if not c["measured"]
        ],
        "cards": cards,
    }
