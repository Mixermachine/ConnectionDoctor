"""Telling apart the three ways "time jumped", because only one of them is ever the path's fault.

A measurement gap can be produced by:

1. **A suspend** — the machine slept. On Linux `CLOCK_MONOTONIC` excludes suspend time while
   `CLOCK_REALTIME` includes it, so realtime advances and monotonic does not.
2. **A deschedule** — the process was starved (GC, a busy CPU, a paused VM). Both clocks advance
   together; nothing about the network changed.
3. **An NTP step** — the wall clock was corrected. Realtime jumps, monotonic does not, and the
   *network was fine the whole time*.

All three look identical in a naive timeline, and all three have been misreported as network loss by
real tools. So this module names them separately and never returns a network verdict:

* `suspend` / `process_stall` are **ours** — the analyser excludes those windows.
* `ntp_step` makes the window `clock_unstable`: timestamps are not comparable across it, so no
  latency claim may be made — but silence during it is not evidence of anything either.
* `stable` means only "no jump was observed", never "the clock is accurate".

Precision is bounded and stated: with 1 Hz realtime/monotonic pairs, an offset is only known to about
half the sampling interval, so `uncertainty_ns` is reported and packets outside the validity window
are marked `ts_uncertain` rather than used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Any

# Thresholds are deliberately generous: a false "suspend" hides a real network event, so only
# something clearly larger than scheduling noise is called a jump.
DEFAULT_STALL_MS = 250.0
DEFAULT_SUSPEND_MS = 500.0
DEFAULT_STEP_MS = 250.0
DEFAULT_VALIDITY_S = 5.0


@dataclass(slots=True)
class ClockSample:
    mono_ns: int
    real_ns: int
    server_rt_ns: int | None = None


@dataclass(slots=True)
class ClockEvent:
    kind: str  # suspend | process_stall | ntp_step
    at_mono_ns: int
    delta_mono_ms: float
    delta_real_ms: float

    @property
    def ours(self) -> bool:
        """True when the jump is this machine's, not the network's."""
        return self.kind in ("suspend", "process_stall")

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "at_mono_ns": self.at_mono_ns,
            "delta_mono_ms": round(self.delta_mono_ms, 3),
            "delta_real_ms": round(self.delta_real_ms, 3),
            "ours": self.ours,
        }


@dataclass(slots=True)
class ClockAssessment:
    regime: str
    events: list[ClockEvent] = field(default_factory=list)
    offset_ns: int | None = None
    uncertainty_ns: int | None = None
    samples: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        """Whether latency may be computed at all across this window."""
        return self.regime in ("stable", "suspend", "process_stall")

    def as_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "usable": self.usable,
            "offset_ns": self.offset_ns,
            "uncertainty_ns": self.uncertainty_ns,
            "samples": self.samples,
            "events": [e.as_dict() for e in self.events],
            "notes": self.notes,
        }


class ClockTracker:
    """Consumes paired (monotonic, realtime) samples and classifies any jump between them."""

    def __init__(
        self,
        *,
        stall_ms: float = DEFAULT_STALL_MS,
        suspend_ms: float = DEFAULT_SUSPEND_MS,
        step_ms: float = DEFAULT_STEP_MS,
        validity_s: float = DEFAULT_VALIDITY_S,
        expected_interval_ns: int = 1_000_000_000,
    ) -> None:
        self.stall_ns = int(stall_ms * 1e6)
        self.suspend_ns = int(suspend_ms * 1e6)
        self.step_ns = int(step_ms * 1e6)
        self.validity_ns = int(validity_s * 1e9)
        # The sampling cadence. Without it, a 1 Hz sample interval looks exactly like a 1 s
        # deschedule -- which is what the first version did, reporting a perfectly steady clock as
        # "process_stall" purely because it sampled once a second.
        self.expected_interval_ns = int(expected_interval_ns)
        self.samples: list[ClockSample] = []
        self.events: list[ClockEvent] = []

    # -- sampling --------------------------------------------------------------
    def add(self, *, mono_ns: int, real_ns: int, server_rt_ns: int | None = None) -> ClockEvent | None:
        """Record one pair. Returns an event when this sample reveals a jump."""
        previous = self.samples[-1] if self.samples else None
        sample = ClockSample(mono_ns=int(mono_ns), real_ns=int(real_ns), server_rt_ns=server_rt_ns)
        self.samples.append(sample)
        if previous is None:
            return None

        delta_mono = sample.mono_ns - previous.mono_ns
        delta_real = sample.real_ns - previous.real_ns
        event = self._classify(previous, sample, delta_mono, delta_real)
        if event is not None:
            self.events.append(event)
        return event

    def _classify(
        self, previous: ClockSample, sample: ClockSample, delta_mono: int, delta_real: int
    ) -> ClockEvent | None:
        drift = delta_real - delta_mono
        expected = self.expected_interval_ns
        # How much longer than the sampling cadence monotonic took. This is the only interval-
        # independent way to ask "was the process late?", and it is why the cadence must be known.
        excess = delta_mono - expected

        # Monotonic barely moved while realtime advanced: the machine slept. Linux CLOCK_MONOTONIC
        # excludes suspend time, so this is the signature. Ours.
        if delta_mono < expected // 2 and delta_real > expected:
            return ClockEvent("suspend", sample.mono_ns, delta_mono / 1e6, delta_real / 1e6)

        # Monotonic advanced normally but realtime moved extra: a wall-clock correction. The process
        # was running the whole time, so this is NOT our deschedule -- but timestamps across it are
        # not comparable. Checked before the stall branch for exactly that reason.
        if abs(drift) > self.step_ns and excess < self.stall_ns:
            return ClockEvent("ntp_step", sample.mono_ns, delta_mono / 1e6, delta_real / 1e6)

        # Both clocks advanced, and further than the cadence: the process was not scheduled. Ours.
        if excess > self.stall_ns and abs(drift) <= self.stall_ns:
            return ClockEvent("process_stall", sample.mono_ns, delta_mono / 1e6, delta_real / 1e6)

        # Anything else with a large drift is still a clock anomaly, never a network event.
        if abs(drift) > self.step_ns:
            return ClockEvent("ntp_step", sample.mono_ns, delta_mono / 1e6, delta_real / 1e6)
        return None

    # -- assessment ------------------------------------------------------------
    def assess(self) -> ClockAssessment:
        if len(self.samples) < 2:
            return ClockAssessment(
                regime="insufficient",
                samples=len(self.samples),
                notes=["fewer than two samples: nothing can be said about the clock"],
            )

        offsets = [
            s.server_rt_ns - s.real_ns for s in self.samples if s.server_rt_ns is not None
        ]
        offset = int(median(offsets)) if offsets else None
        # With 1 Hz pairs the offset is only known to about half the interval. Reporting this is
        # what stops a 500 ms "latency" being quoted from a measurement that could not see it.
        gaps = [
            b.mono_ns - a.mono_ns
            for a, b in zip(self.samples, self.samples[1:])
        ]
        uncertainty = int(max(gaps) / 2) if gaps else None

        kinds = {e.kind for e in self.events}
        if "ntp_step" in kinds:
            regime = "clock_unstable"
        elif "suspend" in kinds:
            regime = "suspend"
        elif "process_stall" in kinds:
            regime = "process_stall"
        else:
            regime = "stable"

        notes: list[str] = []
        if regime == "clock_unstable":
            notes.append(
                "the wall clock stepped during the window: timestamps across it are not comparable, "
                "so no latency claim may be made -- and the silence it creates is not evidence"
            )
        if regime == "suspend":
            notes.append("the machine suspended: those seconds are ours, not the path's")
        if regime == "process_stall":
            notes.append("the process was descheduled: those seconds are ours, not the path's")
        if uncertainty is not None and uncertainty > 250_000_000:
            notes.append(
                f"offset uncertainty {uncertainty / 1e6:.0f} ms: sampling is too coarse for "
                "sub-100 ms latency claims"
            )

        return ClockAssessment(
            regime=regime,
            events=list(self.events),
            offset_ns=offset,
            uncertainty_ns=uncertainty,
            samples=len(self.samples),
            notes=notes,
        )

    def is_uncertain(self, *, mono_ns: int) -> bool:
        """Whether a timestamp sits outside the validity window of the nearest stable sample.

        Used to mark individual packets `ts_uncertain` instead of silently trusting them.
        """
        if not self.samples:
            return True
        nearest = min(self.samples, key=lambda s: abs(s.mono_ns - mono_ns))
        if abs(nearest.mono_ns - mono_ns) > self.validity_ns:
            return True
        return any(
            abs(event.at_mono_ns - mono_ns) <= self.validity_ns and event.kind == "ntp_step"
            for event in self.events
        )
