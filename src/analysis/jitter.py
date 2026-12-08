"""Interarrival jitter, RFC 3550 style, with its limits stated rather than assumed.

The estimator is the standard one::

    D(i,j) = (R_j - R_i) - (S_j - S_i)
    J      = J + (|D| - J) / 16

It is used here for one reason: it is what a media stack actually computes, so the number is
comparable with what Teams reports. Two honest caveats are attached to every report:

* **It measures transit variation, not path jitter.** A constant one-way delay cancels; a clock
  *rate* difference does not. Two machines whose clocks differ by 10 ppm drift 10 ms per 1000 s, and
  over a long run that appears as jitter. The report says so when the window is long enough for it
  to matter.
* **It assumes in-order arrival.** Reordering makes |D| large for the reordered pair. That is
  reported as `reorder_contaminated` rather than silently folded into the jitter figure, because
  "jitter" and "reordering" are different findings and the user's symptom can be either.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# RFC 3550's gain: 1/16.
GAIN_DIVISOR = 16
# Above this, clock rate drift is a plausible contributor and the report says so.
DRIFT_WARNING_WINDOW_S = 600.0


@dataclass(slots=True)
class JitterReport:
    samples: int = 0
    jitter_ns: float = 0.0
    mean_abs_d_ns: float = 0.0
    max_abs_d_ns: int = 0
    reorder_contaminated: int = 0
    window_s: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def jitter_ms(self) -> float:
        return round(self.jitter_ns / 1e6, 3)

    def as_dict(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "jitter_ms": self.jitter_ms,
            "mean_abs_d_ms": round(self.mean_abs_d_ns / 1e6, 3),
            "max_abs_d_ms": round(self.max_abs_d_ns / 1e6, 3),
            "reorder_contaminated": self.reorder_contaminated,
            "window_s": round(self.window_s, 3),
            "notes": self.notes,
        }


class JitterEstimator:
    """RFC 3550 interarrival jitter over (send, arrival) timestamp pairs."""

    def __init__(self) -> None:
        self._last_send: int | None = None
        self._last_arrival: int | None = None
        self._jitter_ns = 0.0
        self._sum_abs_d = 0
        self._max_abs_d = 0
        self._samples = 0
        self._contaminated = 0
        self._first_arrival: int | None = None
        self._last_arrival_seen: int | None = None
        self._last_seq: int | None = None

    def add(self, *, send_ns: int, arrival_ns: int, seq: int | None = None) -> None:
        if self._last_send is not None and self._last_arrival is not None:
            d = (arrival_ns - self._last_arrival) - (send_ns - self._last_send)
            self._samples += 1
            self._jitter_ns += (abs(d) - self._jitter_ns) / GAIN_DIVISOR
            self._sum_abs_d += abs(d)
            self._max_abs_d = max(self._max_abs_d, abs(d))
            # An out-of-order arrival makes this |D| meaningless as jitter.
            if seq is not None and self._last_seq is not None and seq < self._last_seq:
                self._contaminated += 1
        if seq is not None:
            self._last_seq = seq
        self._last_send = send_ns
        self._last_arrival = arrival_ns
        if self._first_arrival is None:
            self._first_arrival = arrival_ns
        self._last_arrival_seen = arrival_ns

    def report(self) -> JitterReport:
        window_s = 0.0
        if self._first_arrival is not None and self._last_arrival_seen is not None:
            window_s = (self._last_arrival_seen - self._first_arrival) / 1e9
        notes: list[str] = []
        if self._samples == 0:
            notes.append("no interval was measurable: jitter is unobserved, not zero")
        if self._contaminated:
            notes.append(
                f"{self._contaminated} out-of-order arrival(s): the jitter figure includes "
                "reordering, which is a different finding"
            )
        if window_s > DRIFT_WARNING_WINDOW_S:
            notes.append(
                f"window {window_s:.0f}s is long enough for clock rate drift to appear as jitter "
                "(10 ppm over this window is tens of milliseconds)"
            )
        mean = self._sum_abs_d / self._samples if self._samples else 0.0
        return JitterReport(
            samples=self._samples,
            jitter_ns=self._jitter_ns,
            mean_abs_d_ns=mean,
            max_abs_d_ns=self._max_abs_d,
            reorder_contaminated=self._contaminated,
            window_s=window_s,
            notes=notes,
        )


def jitter_from_pairs(pairs: list[tuple[int, int]], *, seqs: list[int] | None = None) -> JitterReport:
    """Convenience wrapper over `(send_ns, arrival_ns)` pairs in arrival order."""
    estimator = JitterEstimator()
    for index, (send_ns, arrival_ns) in enumerate(pairs):
        seq = seqs[index] if seqs is not None and index < len(seqs) else None
        estimator.add(send_ns=send_ns, arrival_ns=arrival_ns, seq=seq)
    return estimator.report()
