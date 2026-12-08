"""A per-second timeline, which is what a human actually reads when a call broke up.

The rule this module enforces is the same one as everywhere else, applied to a table: **a second
with no data is `unobserved`, not `0`**. A row of zeros reads as "we measured, nothing arrived", and
that is the claim the whole project exists to avoid making without evidence.

Overlays, in the order a reader needs them:

* a **gap** marks the seconds it spans, with its true duration from `gaps.py`;
* a **stall** marks the seconds this machine was not running, and those seconds are excluded from any
  deficit reading — a suspended laptop and a dead network produce the same server-side silence;
* an **excluded** marker for a planned pause, because a deliberate silence is not a fault.

The renderer is deliberately plain markdown: it is meant to be pasted into an ISP ticket, where a
table that survives a plain-text mail client is worth more than a pretty one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

SECOND_NS = 1_000_000_000


@dataclass(slots=True)
class SecondRow:
    offset_s: int
    received: dict[str, int] = field(default_factory=dict)
    expected: dict[str, int] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)

    @property
    def observed(self) -> bool:
        """Whether this second carries any measurement at all."""
        return bool(self.received)

    @property
    def short(self) -> bool:
        """A second where fewer datagrams arrived than were expected, excluding flagged seconds."""
        if any(flag in ("stall", "excluded:pause") for flag in self.flags):
            return False
        return any(
            self.received.get(family, 0) < expected
            for family, expected in self.expected.items()
            if expected > 0
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "offset_s": self.offset_s,
            "received": dict(sorted(self.received.items())),
            "expected": dict(sorted(self.expected.items())),
            "flags": list(self.flags),
            "observed": self.observed,
            "short": self.short,
        }


def build_timeline(
    buckets: Iterable[dict[str, Any]],
    *,
    families: Sequence[str],
    gaps: Iterable[dict[str, Any]] = (),
    stalls: Iterable[dict[str, Any]] = (),
    expected_per_second: dict[str, int] | None = None,
    pauses: Iterable[tuple[int, int]] = (),
) -> list[SecondRow]:
    """Per-second rows, anchored to the earliest bucket. Absent seconds are still emitted.

    Emitting every second in the span matters: a table that omits the silent seconds looks like a
    continuous measurement with no gaps in it.
    """
    rows: dict[int, SecondRow] = {}
    timestamps: list[int] = []
    for bucket in buckets:
        if bucket.get("direction", "up") != "up":
            continue
        ts = int(bucket["bucket_ts"])
        timestamps.append(ts)
    if not timestamps:
        return []

    origin = min(timestamps)
    span = max(timestamps) - origin
    for offset in range(span + 1):
        rows[offset] = SecondRow(offset_s=offset)

    for bucket in buckets:
        if bucket.get("direction", "up") != "up":
            continue
        offset = int(bucket["bucket_ts"]) - origin
        family = str(bucket["family"])
        row = rows[offset]
        row.received[family] = row.received.get(family, 0) + int(bucket.get("rx") or 0)
        if expected_per_second:
            row.expected[family] = int(expected_per_second.get(family, 0))
        if int(bucket.get("ring_dropped") or 0):
            row.flags.append("ours:ring")

    # Seconds with no bucket at all are still unobserved, not zero: leave `received` empty for them.
    for offset, row in rows.items():
        if row.expected or not expected_per_second:
            for family in families:
                if family not in row.received and expected_per_second:
                    row.expected.setdefault(family, int(expected_per_second.get(family, 0)))

    for gap in gaps:
        # Gap timestamps are absolute; row offsets are relative to the first bucket. Subtracting the
        # origin is what makes the overlay land on the right rows -- without it the marker was placed
        # at second 1.7 billion and nothing was marked at all.
        start_s = int(gap.get("start_ns", 0)) // SECOND_NS - origin
        end_s = int(gap.get("end_ns", 0)) // SECOND_NS - origin
        for offset in range(max(0, start_s), min(span, end_s) + 1):
            row = rows.get(offset)
            if row is not None and "gap" not in row.flags:
                row.flags.append("gap")

    for stall in stalls:
        # A stall has no absolute second; it invalidates the second it lands in and the next.
        for offset in range(0, 2):
            row = rows.get(offset)
            if row is not None and "stall" not in row.flags:
                row.flags.append("stall")

    for start_s, end_s in pauses:
        for offset in range(max(0, start_s), min(span, end_s) + 1):
            row = rows.get(offset)
            if row is not None and "excluded:pause" not in row.flags:
                row.flags.append("excluded:pause")

    return [rows[offset] for offset in sorted(rows)]


def summarise(rows: Sequence[SecondRow], *, families: Sequence[str]) -> dict[str, Any]:
    observed = [row for row in rows if row.observed]
    unobserved = [row for row in rows if not row.observed]
    short = [row for row in rows if row.short]
    return {
        "seconds": len(rows),
        "observed_seconds": len(observed),
        "unobserved_seconds": len(unobserved),
        "short_seconds": len(short),
        "gap_seconds": sum(1 for row in rows if "gap" in row.flags),
        "stall_seconds": sum(1 for row in rows if "stall" in row.flags),
        "families": list(families),
        # Stated explicitly so a reader cannot mistake an unmeasured span for a clean one.
        "unobserved_is_not_clean": True,
    }


def render_timeline(
    rows: Sequence[SecondRow],
    *,
    families: Sequence[str],
    title: str = "Timeline",
    max_rows: int = 600,
) -> str:
    """Markdown table for a ticket. `unobserved` is written in words, never as `0`."""
    header = ["s"] + [f"{family} rx" for family in families] + ["flag"]
    lines = [f"### {title}", "", "| " + " | ".join(header) + " |",
             "|" + "---|" * len(header)]
    shown = rows[:max_rows]
    for row in shown:
        cells = [str(row.offset_s)]
        for family in families:
            if family not in row.received:
                cells.append("unobserved")
            else:
                cells.append(str(row.received[family]))
        cells.append(", ".join(row.flags) or "")
        lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > max_rows:
        lines.append("")
        lines.append(f"_{len(rows) - max_rows} further second(s) omitted from this table._")
    lines.append("")
    lines.append(
        "A second marked `unobserved` was not measured. It is not a second in which nothing "
        "arrived, and it must not be read as one."
    )
    return "\n".join(lines) + "\n"
