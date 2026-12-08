"""Process-wide instrument state.

Everything ``/api/status`` needs to answer "is the instrument itself healthy" lives here. The point
(plan §3, integrity veto) is that server-side trouble is *visible* rather than being silently
reported as path loss, so every counter is monotonic and every queue exposes its depth.
"""

from __future__ import annotations

import os
import shutil
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class InstrumentState:
    started_at_wall: float = field(default_factory=time.time)
    started_at_mono: float = field(default_factory=time.monotonic)
    counters: Counter = field(default_factory=Counter)
    depths: dict[str, Callable[[], float]] = field(default_factory=dict)
    # Named component reports (receive path, writer, analysis). Kept as callables so /api/status
    # never reaches into a subsystem directly and a missing component reads as absent, not zero.
    providers: dict[str, Callable[[], object]] = field(default_factory=dict)
    admission_state: str = "closed"
    extra: dict[str, object] = field(default_factory=dict)

    # -- counters --------------------------------------------------------------
    def incr(self, name: str, amount: int = 1) -> None:
        self.counters[name] += amount

    def get(self, name: str, default: int = 0) -> int:
        return self.counters.get(name, default)

    def snapshot_counters(self) -> dict[str, int]:
        return dict(self.counters)

    # -- gauges ----------------------------------------------------------------
    def register_depth(self, name: str, getter: Callable[[], float]) -> None:
        self.depths[name] = getter

    @property
    def uptime_s(self) -> float:
        return time.monotonic() - self.started_at_mono

    def snapshot(self) -> dict[str, object]:
        counters = self.snapshot_counters()
        return {
            "version": self.extra.get("version", "unknown"),
            "build_sha": self.extra.get("build_sha", "unknown"),
            "admission_state": self.admission_state,
            "uptime_s": round(self.uptime_s, 3),
            "started_at_wall": round(self.started_at_wall, 3),
            "counters": counters,
            "queue_depths": {name: round(fn(), 3) for name, fn in self.depths.items()},
            "disk_free_bytes": disk_free_bytes(self.extra.get("data_dir")),
            # Named explicitly because a non-zero value here is the difference between
            # "the path dropped it" and "we dropped it" (plan §3 integrity veto).
            "rxq_dropped": counters.get("rxq_dropped", 0),
            "ring_dropped": counters.get("ring_dropped", 0),
            "echo_suppressed": counters.get("echo_suppressed", 0),
            "echo_tx_dropped": counters.get("echo_tx_dropped", 0),
            "writer_errors": counters.get("writer_errors", 0),
            "instrument_age_s": round(self.uptime_s, 3),
            "components": {
                name: fn() for name, fn in self.providers.items()
            },
        }


def disk_free_bytes(path: object) -> int | None:
    if not path:
        return None
    try:
        return shutil.disk_usage(os.fspath(path)).free  # type: ignore[arg-type]
    except OSError:
        return None


STATE = InstrumentState()
