"""Measuring this machine's timing floor, because every "small" number depends on it.

A verdict that says "20 ms of jitter" is meaningless if the clock cannot resolve better than 15 ms, and
an inversion that the report calls reordering may be nothing but timer granularity. The plan requires
the floor to be measured per OS and embedded in every verdict, so this module measures it rather than
quoting folklore about QPC or `timeBeginPeriod`.

Two separate questions, measured separately:

* **Resolution** — the smallest non-zero difference between two consecutive timer reads. On Windows
  this is typically 100 ns from QPC, but a coarse platform timer can make it milliseconds.
* **Round-trip floor** — the smallest loopback UDP round trip achievable, which includes the scheduler
  and the socket path. This is the number that bounds what a network measurement can claim about a
  local-only path.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(slots=True)
class TimerFloor:
    resolution_ns: int
    roundtrip_p50_ns: int
    roundtrip_min_ns: int
    samples: int
    platform: str
    notes: list[str]

    @property
    def sub_millisecond(self) -> bool:
        """Whether sub-millisecond work is resolvable HERE.

        Requires a completed measurement: an unmeasured round trip is 0 ns, and `0 < 1 ms` would
        report the best possible timing floor for a machine that was never measured. That is the same
        "unobserved is not zero" error this project keeps finding, in a property of its own.
        """
        if self.samples <= 0 or self.roundtrip_p50_ns <= 0:
            return False
        return self.resolution_ns < 1_000_000 and self.roundtrip_p50_ns < 1_000_000

    def as_dict(self) -> dict[str, Any]:
        return {
            "resolution_ns": self.resolution_ns,
            "roundtrip_p50_ns": self.roundtrip_p50_ns,
            "roundtrip_min_ns": self.roundtrip_min_ns,
            "samples": self.samples,
            "platform": self.platform,
            "sub_millisecond": self.sub_millisecond,
            "notes": self.notes,
        }

    def summary_line(self) -> str:
        """One line for the verdict file: the reader needs to know what the numbers rest on."""
        return (
            f"timer floor: {self.resolution_ns} ns resolution, "
            f"{self.roundtrip_p50_ns / 1000:.0f} us loopback p50 ({self.platform})"
        )


def measure_resolution(
    *, samples: int = 2000, reader: Callable[[], int] = time.perf_counter_ns
) -> int:
    """Smallest non-zero delta between consecutive reads: the timer's actual granularity."""
    smallest: int | None = None
    previous = reader()
    for _ in range(samples):
        current = reader()
        delta = current - previous
        if delta > 0 and (smallest is None or delta < smallest):
            smallest = delta
        previous = current
    return int(smallest or 0)


def measure_roundtrip(*, samples: int = 200, reader: Callable[[], int] = time.perf_counter_ns) -> list[int]:
    """Loopback UDP round trips, which include the scheduler and the socket path."""
    results: list[int] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(1.0)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(1.0)
            address = server.getsockname()
            for _ in range(samples):
                started = reader()
                try:
                    client.sendto(b"calibrate", address)
                    server.recvfrom(64)
                except (OSError, socket.timeout):
                    continue
                results.append(reader() - started)
    return results


def calibrate(*, resolution_samples: int = 2000, roundtrip_samples: int = 200) -> TimerFloor:
    resolution = measure_resolution(samples=resolution_samples)
    trips = sorted(measure_roundtrip(samples=roundtrip_samples))
    notes: list[str] = []
    if not trips:
        notes.append("no loopback round trip completed: the floor is unmeasured, not zero")
    if resolution >= 1_000_000:
        notes.append(
            "the timer resolves only to milliseconds: sub-millisecond inversions are NOT detectable "
            "on this machine and must be reported as reorder_below_floor"
        )
    if trips and trips[len(trips) // 2] >= 1_000_000:
        notes.append(
            "loopback round trip is above 1 ms: jitter and RTT figures include scheduler noise"
        )
    return TimerFloor(
        resolution_ns=resolution,
        roundtrip_p50_ns=trips[len(trips) // 2] if trips else 0,
        roundtrip_min_ns=trips[0] if trips else 0,
        samples=len(trips),
        platform=_platform_name(),
        notes=notes,
    )


def _platform_name() -> str:
    import platform
    import sys

    return f"{sys.platform}/{platform.machine()}"
