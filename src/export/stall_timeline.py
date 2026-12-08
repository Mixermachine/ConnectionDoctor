"""The artefact the whole instrument exists to produce: `stall-timeline.md` for an ISP ticket.

An ISP cannot act on "the internet keeps dropping". It can act on a document that says which seconds
were measured, which direction and address family stopped, how long each silence lasted, and — the
part most reports leave out — **what was not measured at all**.

Three rules, all of which are about not overstating:

1. A second that was not measured is written as `unobserved`, never as a zero. A zero is a
   measurement; an absent one is not.
2. A mode that was granted and never ran appears in "what this run does not cover", because a report
   that silently omits video looks like a report that cleared video.
3. Nothing here attributes a cause beyond what was observed. Gaps are listed with the attribution the
   analyser recorded, and `unattributed` stays `unattributed`.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from src.analysis.timeline import build_timeline, render_timeline, summarise


def _modes(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(v) for v in (value or [])] if isinstance(value, (list, tuple)) else []


def _iso(ts: float | None) -> str:
    if not ts:
        return "unobserved"
    import datetime

    return datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )


def _family_columns(buckets: Iterable[dict[str, Any]]) -> list[str]:
    families = {str(b.get("family")) for b in buckets if b.get("family")}
    return sorted(families)


def render_stall_timeline(
    *,
    session: dict[str, Any],
    buckets: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    cards: dict[str, Any] | None = None,
    stalls: list[dict[str, Any]] | None = None,
    expected_per_second: dict[str, int] | None = None,
    max_rows: int = 600,
) -> str:
    """Render the document. Pure: same inputs, same output, no clock, no I/O."""
    families = _family_columns(buckets)
    # `gap_events` stores `start_ts`/`end_ts` as REAL seconds; the timeline overlay wants
    # nanoseconds. Without this conversion the overlay landed nowhere and every gap in the document
    # was invisible in the table -- the rows said `gap: 0` next to a gap list with entries in it.
    overlay = [
        {
            "start_ns": int(round(float(gap["start_ts"]) * 1e9)),
            "end_ns": int(round(float(gap["end_ts"] if gap.get("end_ts") is not None
                                        else gap["start_ts"]) * 1e9)),
        }
        for gap in gaps
        if gap.get("start_ts") is not None
    ]
    rows = build_timeline(
        buckets,
        families=families,
        gaps=overlay,
        stalls=stalls or (),
        expected_per_second=expected_per_second,
    )
    summary = summarise(rows, families=families)

    out: list[str] = []
    out.append("# ConnectionDoctor stall timeline")
    out.append("")
    out.append("| field | value |")
    out.append("|---|---|")
    out.append(f"| session | `{session.get('session_id')}` |")
    out.append(f"| device | {session.get('device_label') or 'unobserved'} |")
    out.append(f"| modes granted | {', '.join(_modes(session.get('modes'))) or 'none recorded'} |")
    out.append(f"| started | {_iso(session.get('created_at'))} |")
    out.append(f"| stopped | {_iso(session.get('closed_at'))} |")
    out.append(f"| state | {session.get('state') or 'unobserved'} |")
    out.append(f"| grant | `{session.get('grant_id') or 'none'}` |")
    out.append(f"| server build | `{session.get('build_sha') or 'unknown'}` |")
    out.append("")
    out.append(
        "Everything below was measured from this machine to this server. It is not a claim about "
        "anyone else's line, and it is not a claim about a time when no measurement was running."
    )
    out.append("")

    out.append("## Summary")
    out.append("")
    out.append("| measure | value |")
    out.append("|---|---|")
    out.append(f"| seconds in span | {summary['seconds']} |")
    out.append(f"| seconds measured | {summary['observed_seconds']} |")
    out.append(f"| seconds NOT measured | {summary['unobserved_seconds']} |")
    if expected_per_second:
        out.append(f"| seconds short of expected | {summary['short_seconds']} |")
    else:
        out.append(
            "| seconds short of expected | not compared (the server recorded no per-second "
            "expectation for this session) |"
        )
    out.append(f"| seconds flagged gap | {summary['gap_seconds']} |")
    out.append(f"| address families seen | {', '.join(families) or 'none'} |")
    out.append("")
    out.append(
        "A second that was not measured is listed as `unobserved`. It is **not** a second in which "
        "nothing arrived, and it must not be read as one."
    )
    out.append("")

    out.append("## Silences")
    out.append("")
    if not gaps:
        out.append(
            "No gap rows were recorded for this session. That is not the same as \"no silences "
            "occurred\": it means the gap recorder produced nothing for this run."
        )
    else:
        out.append("| start (offset s) | duration ms | missing | family | stream | attribution |")
        out.append("|---|---|---|---|---|---|")
        for gap in gaps[:200]:
            out.append(
                "| {start} | {duration} | {missing} | {family} | {stream} | {attribution} |".format(
                    start=gap.get("start_ts", "unobserved"),
                    duration=(
                        round(float(gap["duration_ms"]), 1)
                        if gap.get("duration_ms") is not None
                        else "unobserved"
                    ),
                    missing=gap.get("missing", "unobserved"),
                    family=gap.get("family", "unobserved"),
                    stream=gap.get("stream_id", "unobserved"),
                    attribution=gap.get("axis_a") or "unattributed",
                )
            )
        if len(gaps) > 200:
            out.append("")
            out.append(f"_{len(gaps) - 200} further gap(s) omitted._")
    out.append("")

    if cards:
        out.append("## What this run does not cover")
        out.append("")
        not_measured = cards.get("modes_not_measured") or []
        if not not_measured:
            out.append("Every granted mode was measured.")
        else:
            out.append("| mode | reason |")
            out.append("|---|---|")
            for item in not_measured:
                out.append(f"| {item['mode']} | {item['reason']} |")
        out.append("")
        out.append(
            "A mode listed here was not measured. Its absence is not evidence that it was healthy."
        )
        out.append("")

    out.append(render_timeline(rows, families=families, title="Per-second arrivals", max_rows=max_rows))
    return "\n".join(out)


def render_csv(buckets: Iterable[dict[str, Any]]) -> str:
    """Per-second rows as CSV, for a spreadsheet or a ticket attachment.

    Columns are fixed and ordered, so two exports can be diffed. A missing value is an empty cell,
    never `0`.
    """
    import csv
    import io

    columns = [
        "bucket_ts", "stream_id", "family", "direction", "rx", "expected", "lost",
        "jitter_ms", "jitter_p50_ms", "jitter_p95_ms", "jitter_p99_ms", "max_gap_ms",
        "gap_count", "ring_dropped", "rxq_dropped", "echo_sent", "echo_coverage_pct",
    ]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for bucket in buckets:
        writer.writerow(
            ["" if bucket.get(name) is None else bucket.get(name) for name in columns]
        )
    return buffer.getvalue()
