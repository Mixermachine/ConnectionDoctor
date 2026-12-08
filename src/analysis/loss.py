"""How much did not arrive — and only where "how much was sent" is actually known.

The trap this module exists to avoid: a stream with no arrivals looks like 100 % loss, and a stream
whose ledger is missing looks like loss that cannot be checked. Neither is a measurement. So every
report carries a `basis`:

* ``ledger``        — the client recorded the sends; expected is evidence.
* ``nominal-rate``  — expected is inferred from the configured rate. Usable, but a client that
                      stalled produces "loss" that is ours; the caller must have excluded stalls.
* ``unobserved``    — nothing proves anything was sent. Fractions are ``None``, never ``0.0`` and
                      never ``1.0``. A tool that prints "0 % loss" here is lying by omission.

`late` is counted separately from `lost` because a jitter buffer decides which of them a user
experiences: the same network is fine at 200 ms and broken at 50 ms, and averaging that away hides
the only actionable number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

BASIS_LEDGER = "ledger"
BASIS_RATE = "nominal-rate"
BASIS_UNOBSERVED = "unobserved"
BASIS_COUNTS = "ledger-counts"
"""Arrival is known only as a count, not as a set of sequence numbers.

Kept distinct from ``ledger`` on purpose: set arithmetic on synthetic sequence numbers fabricated a
50 % "not arrived" figure for a run in which every sent packet arrived, because the client had paused
and resumed with a gap in its own numbering. A count comparison cannot be wrong in that way.
"""


@dataclass(slots=True)
class LossReport:
    expected: int = 0
    received: int = 0
    lost: int = 0
    late: int = 0
    duplicates: int = 0
    reordered: int = 0
    basis: str = BASIS_UNOBSERVED
    late_by_buffer: dict[int, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def observed(self) -> bool:
        return self.basis != BASIS_UNOBSERVED

    @property
    def loss_fraction(self) -> float | None:
        if not self.observed or self.expected <= 0:
            return None
        return round(self.lost / self.expected, 6)

    @property
    def effective_fraction(self) -> float | None:
        """`lost + late`, because a packet that arrived too late was not usable either."""
        if not self.observed or self.expected <= 0:
            return None
        return round((self.lost + self.late) / self.expected, 6)

    def as_dict(self) -> dict[str, Any]:
        return {
            "basis": self.basis,
            "observed": self.observed,
            "expected": self.expected,
            "received": self.received,
            "lost": self.lost,
            "late": self.late,
            "duplicates": self.duplicates,
            "reordered": self.reordered,
            # None, not 0.0: an unobserved window has no loss figure, and printing one would be a
            # claim the measurement cannot support.
            "loss_fraction": self.loss_fraction,
            "effective_fraction": self.effective_fraction,
            "late_by_buffer": dict(sorted(self.late_by_buffer.items())),
            "notes": self.notes,
        }


def unobserved(*, note: str = "no evidence of what was sent") -> LossReport:
    return LossReport(basis=BASIS_UNOBSERVED, notes=[note])


def count_arrivals(seqs: Iterable[int]) -> dict[str, int]:
    """Duplicates and inversions from a receive-order sequence list."""
    seen: set[int] = set()
    duplicates = 0
    reordered = 0
    highest = None
    for seq in seqs:
        if seq in seen:
            duplicates += 1
            continue
        if highest is not None and seq < highest:
            reordered += 1
        if highest is None or seq > highest:
            highest = seq
        seen.add(seq)
    return {"received": len(seen), "duplicates": duplicates, "reordered": reordered}


def from_ledger(
    *,
    sent_seqs: Sequence[int],
    arrived_seqs: Sequence[int],
    late_by_buffer: dict[int, int] | None = None,
) -> LossReport:
    """Expected comes from the client's own ledger: the strongest basis available."""
    if not sent_seqs:
        return unobserved(note="the ledger recorded no sends in this window")
    sent = set(sent_seqs)
    arrived = set(arrived_seqs)
    counts = count_arrivals(arrived_seqs)
    lost = len(sent - arrived)
    # Anything received that was never sent is a protocol problem, not loss; surface it.
    unexpected = len(arrived - sent)
    notes = []
    if unexpected:
        notes.append(f"{unexpected} arrival(s) had no matching ledger entry: investigate, do not count")
    return LossReport(
        expected=len(sent),
        received=counts["received"],
        lost=lost,
        late=sum((late_by_buffer or {}).values()) if late_by_buffer else 0,
        duplicates=counts["duplicates"],
        reordered=counts["reordered"],
        basis=BASIS_LEDGER,
        late_by_buffer=dict(late_by_buffer or {}),
        notes=notes,
    )


def from_counts(
    *,
    expected: int,
    received: int,
    notes: Iterable[str] = (),
) -> LossReport:
    """Compare counts only. No sequence sets, because the evidence does not contain them.

    This exists because `from_ledger` needs real sequence numbers on BOTH sides. The server exposes
    per-second counts, so arrival is a number; treating it as a set fabricated loss whenever the
    client's own numbering had a hole.
    """
    if expected <= 0:
        return unobserved(note="no sends were recorded in this window")
    received = max(0, min(int(received), int(expected)))
    collected = list(notes) + [
        "arrival is known only as a count: per-sequence attribution needs the server's packet log"
    ]
    return LossReport(
        expected=int(expected),
        received=received,
        lost=int(expected) - received,
        basis=BASIS_COUNTS,
        notes=collected,
    )


def from_rate(
    *,
    rate_hz: float,
    duration_s: float,
    arrived_seqs: Sequence[int],
    late_by_buffer: dict[int, int] | None = None,
    skipped_interval_s: float = 0.0,
) -> LossReport:
    """Expected inferred from the configured rate. Weaker: a stalled sender looks like loss."""
    if rate_hz <= 0 or duration_s <= 0:
        return unobserved(note="rate and duration must both be positive")
    usable = max(0.0, duration_s - skipped_interval_s)
    expected = int(round(rate_hz * usable))
    if expected <= 0:
        return unobserved(note="the window is shorter than one packet interval")
    counts = count_arrivals(arrived_seqs)
    lost = max(0, expected - counts["received"])
    notes = [
        "expected is inferred from the configured rate, so a sender stall appears as loss; "
        "stalls must be excluded before this number is quoted"
    ]
    if skipped_interval_s > 0:
        notes.append(f"{skipped_interval_s:g}s of planned pause excluded from the expectation")
    return LossReport(
        expected=expected,
        received=counts["received"],
        lost=lost,
        late=sum((late_by_buffer or {}).values()) if late_by_buffer else 0,
        duplicates=counts["duplicates"],
        reordered=counts["reordered"],
        basis=BASIS_RATE,
        late_by_buffer=dict(late_by_buffer or {}),
        notes=notes,
    )


def merge(reports: Iterable[LossReport]) -> LossReport:
    """Combine windows. An unobserved window poisons the total rather than being skipped.

    Skipping it would silently shrink the denominator, which is the quietest way to under-report.
    """
    reports = list(reports)
    if not reports:
        return unobserved(note="no windows")
    if any(not r.observed for r in reports):
        return unobserved(note="at least one window had no evidence of what was sent")

    merged = LossReport(basis=BASIS_LEDGER)
    if any(r.basis == BASIS_RATE for r in reports):
        merged.basis = BASIS_RATE
    for report in reports:
        merged.expected += report.expected
        merged.received += report.received
        merged.lost += report.lost
        merged.late += report.late
        merged.duplicates += report.duplicates
        merged.reordered += report.reordered
        for depth, count in report.late_by_buffer.items():
            merged.late_by_buffer[depth] = merged.late_by_buffer.get(depth, 0) + count
    for report in reports:
        for note in report.notes:
            if note not in merged.notes:
                merged.notes.append(note)
    return merged
