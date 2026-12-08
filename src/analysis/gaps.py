"""Sequence holes and reordering: what was missing, for how long, and what came back late.

Three distinctions this module exists to keep, because collapsing any of them produces a wrong
finding downstream:

* **A gap is an observed silence, not a missing sequence number.** The event is defined by arrival
  time (`gap_threshold_ms`), and the missing sequence range is *reported*, not used as the trigger.
  A stream that legitimately pauses (a T3 pause, a mapping window) must not be reported as loss, so
  the caller excludes those windows — this module never decides *why* a silence happened.
* **A late packet does not delete a gap.** A straggler inside `late_window_ms` sets
  `gap_closed_by_late_packet: true` and is counted under `late_*`, and the gap survives with its true
  duration. The user heard silence; that happened, and a later arrival does not unhappen it.
* **Reordering is not a stall.** Inversions are counted, measured by distance, and a dense burst is
  `reorder_storm` — a distinct class. Reporting a reorder storm as a stall is the classic way to
  blame the path for something a jitter buffer handles fine.

Timing floor: the receiver's clock has a resolution. Inversions smaller than the floor are counted as
`reorder_below_floor` rather than guessed at, and the report says which regime produced the number
(Windows QPC ~1 ms, Linux kernel timestamps sub-millisecond).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

DEFAULT_LATE_WINDOW_MS = 200
DEFAULT_REORDER_STORM_INVERSIONS = 20
DEFAULT_TIMING_FLOOR_NS = 1_000_000  # 1 ms: the Windows QPC floor, stated rather than assumed away


def gap_threshold_ms(nominal_spacing_ns: int) -> float:
    """Detection threshold, decoupled from grading (plan decision): `max(100, 3 x spacing)`."""
    return max(100.0, 3.0 * (nominal_spacing_ns / 1e6))


@dataclass(slots=True)
class GapEvent:
    """One observed silence. Mutable only through `close_by_late_packet`."""

    start_ns: int
    end_ns: int
    missing: int
    first_missing_seq: int | None
    last_missing_seq: int | None
    closed_by_late_packet: bool = False
    late_count: int = 0

    @property
    def duration_ms(self) -> float:
        return round((self.end_ns - self.start_ns) / 1e6, 3)

    def as_dict(self) -> dict[str, object]:
        return {
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ms": self.duration_ms,
            "missing": self.missing,
            "first_missing_seq": self.first_missing_seq,
            "last_missing_seq": self.last_missing_seq,
            "closed_by_late_packet": self.closed_by_late_packet,
            "late_count": self.late_count,
        }


@dataclass(slots=True)
class ReorderStats:
    arrivals: int = 0
    inversions: int = 0
    below_floor: int = 0
    distances: list[int] = field(default_factory=list)
    storm_windows: int = 0

    @property
    def rate(self) -> float:
        return round(self.inversions / self.arrivals, 6) if self.arrivals else 0.0

    @property
    def density(self) -> float:
        """RFC 4737-style: reordered/expected. Identical to inversion rate, defined once."""
        return self.rate

    def _pct(self, p: float) -> float:
        if not self.distances:
            return 0.0
        ordered = sorted(self.distances)
        idx = min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))
        return float(ordered[idx])

    def as_dict(self) -> dict[str, object]:
        return {
            "arrivals": self.arrivals,
            "inversions": self.inversions,
            "reorder_rate": self.rate,
            "reorder_density": self.density,
            "distance_p50": self._pct(0.50),
            "distance_p95": self._pct(0.95),
            "distance_max": max(self.distances) if self.distances else 0,
            "below_floor": self.below_floor,
            "storm_windows": self.storm_windows,
        }


class SequenceTracker:
    """Consumes arrivals in *receive* order and reports holes, late arrivals and inversions.

    One tracker per (stream, family): the replay window is per lane, so holes are per lane too.
    """

    def __init__(
        self,
        *,
        nominal_spacing_ns: int,
        late_window_ms: int = DEFAULT_LATE_WINDOW_MS,
        storm_inversions: int = DEFAULT_REORDER_STORM_INVERSIONS,
        timing_floor_ns: int = DEFAULT_TIMING_FLOOR_NS,
        retain_gaps: int = 64,
    ) -> None:
        self.threshold_ns = int(gap_threshold_ms(nominal_spacing_ns) * 1e6)
        self.late_window_ns = int(late_window_ms * 1e6)
        self.storm_inversions = int(storm_inversions)
        self.timing_floor_ns = int(timing_floor_ns)
        self.retain_gaps = int(retain_gaps)

        self.stats = ReorderStats()
        self.gaps: list[GapEvent] = []
        self._last_rx_ns: int | None = None
        self._last_seq: int | None = None
        self._highest_seq: int | None = None
        self._storm_window_start: int | None = None
        self._storm_count = 0
        self._open: GapEvent | None = None

    # -- arrivals --------------------------------------------------------------
    def add(self, *, seq: int, rx_rt_ns: int) -> GapEvent | None:
        """Record one arrival. Returns a gap event when this arrival closes a silence."""
        self.stats.arrivals += 1
        gap: GapEvent | None = None

        if self._last_rx_ns is not None and rx_rt_ns - self._last_rx_ns > self.threshold_ns:
            gap = self._emit_gap(self._last_rx_ns, rx_rt_ns, seq)

        if self._highest_seq is not None and seq < self._highest_seq:
            self._note_inversion(seq, rx_rt_ns)
        elif self._highest_seq is None or seq > self._highest_seq:
            self._highest_seq = seq

        self._maybe_close_by_late(seq, rx_rt_ns)

        self._last_rx_ns = rx_rt_ns
        self._last_seq = seq
        return gap

    def _emit_gap(self, start_ns: int, end_ns: int, next_seq: int) -> GapEvent:
        first_missing = last_missing = None
        missing = 0
        if self._last_seq is not None and next_seq > self._last_seq:
            first_missing = self._last_seq + 1
            last_missing = next_seq - 1
            missing = last_missing - first_missing + 1
        event = GapEvent(
            start_ns=start_ns,
            end_ns=end_ns,
            missing=missing,
            first_missing_seq=first_missing,
            last_missing_seq=last_missing,
        )
        self.gaps.append(event)
        if len(self.gaps) > self.retain_gaps:
            del self.gaps[0 : len(self.gaps) - self.retain_gaps]
        return event

    def _note_inversion(self, seq: int, rx_rt_ns: int) -> None:
        distance = int(self._highest_seq - seq) if self._highest_seq is not None else 0
        self.stats.inversions += 1
        self.stats.distances.append(distance)
        # An inversion this small may be clock resolution rather than the network.
        if rx_rt_ns - self._last_rx_ns < self.timing_floor_ns if self._last_rx_ns else False:
            self.stats.below_floor += 1
        if self._storm_window_start is None or rx_rt_ns - self._storm_window_start >= 1_000_000_000:
            self._storm_window_start = rx_rt_ns
            self._storm_count = 0
        self._storm_count += 1
        if self._storm_count == self.storm_inversions:
            self.stats.storm_windows += 1

    def _maybe_close_by_late(self, seq: int, rx_rt_ns: int) -> None:
        """A straggler inside the late window closes the hole but does not delete the gap."""
        for event in reversed(self.gaps):
            if rx_rt_ns - event.end_ns > self.late_window_ns:
                return
            if (
                event.first_missing_seq is not None
                and event.last_missing_seq is not None
                and event.first_missing_seq <= seq <= event.last_missing_seq
            ):
                event.closed_by_late_packet = True
                event.late_count += 1
                return

    # -- reporting -------------------------------------------------------------
    def late_loss(self, buffers_ms: Iterable[int] = (0, 50, 100, 150, 200)) -> dict[int, int]:
        """How many late packets a jitter buffer of each depth would have discarded.

        Reported at several depths on purpose: "loss" depends entirely on the buffer, and a single
        number would hide that the same network is fine at 200 ms and broken at 50 ms.
        """
        out: dict[int, int] = {}
        for depth in buffers_ms:
            window = int(depth * 1e6)
            out[int(depth)] = sum(
                1 for event in self.gaps if event.closed_by_late_packet and event.end_ns - event.start_ns > window
            )
        return out

    def as_dict(self) -> dict[str, object]:
        return {
            "threshold_ms": round(self.threshold_ns / 1e6, 3),
            "gaps": [g.as_dict() for g in self.gaps],
            "gap_count": len(self.gaps),
            "late_gaps": sum(1 for g in self.gaps if g.closed_by_late_packet),
            "reorder": self.stats.as_dict(),
            "late_loss": self.late_loss(),
        }


def detect_gaps(
    arrivals: Iterable[tuple[int, int]],
    *,
    nominal_spacing_ns: int,
    late_window_ms: int = DEFAULT_LATE_WINDOW_MS,
) -> SequenceTracker:
    """Convenience wrapper: feed `(seq, rx_rt_ns)` pairs in receive order."""
    tracker = SequenceTracker(
        nominal_spacing_ns=nominal_spacing_ns, late_window_ms=late_window_ms
    )
    for seq, rx_ns in arrivals:
        tracker.add(seq=seq, rx_rt_ns=rx_ns)
    return tracker
