"""1 Hz counters for the ingest path, and the instrument ledger.

Phase 1 counts what arrived and what *we* dropped. That is deliberate: the analysis primitives
(loss, jitter, gaps, attribution) are Phase 2. What matters now is that nothing here overstates what
was measured.

Two rules, both of which exist because the alternative produces a false diagnosis:

* A bucket row never claims more than it measured: ``expected`` stays 0 and ``loss_pct`` stays NULL
  until a rate model exists. A NULL renders as `not measured`; a zero would render as "measured, and
  clean" (plan §4.5 honesty rule).
* Socket-level drops are recorded **per family and second**, not smeared across streams. ``SO_RXQ_OVFL``
  is a property of the socket, so attributing one delta to eight streams would invent eight drops.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from src.storage.repository import q_insert_bucket, q_insert_instrument_sample
from src.udp.rings import Sample


@dataclass(slots=True)
class _Second:
    rx: int = 0
    ring_delta: int = 0
    bytes: int = 0


@dataclass(slots=True)
class BucketCounter:
    """Accumulates per-second per-stream counts and hands finished seconds to the writer."""

    writer: Any
    _buckets: dict[tuple[int, int, str, str, int], _Second] = field(default_factory=dict)
    _sessions_seen: set[int] = field(default_factory=set)
    rows_written: int = 0

    def add(
        self,
        *,
        session_id: int,
        stream_id: int,
        family: str,
        direction: str,
        rx_rt_ns: int,
        size: int,
    ) -> None:
        key = (session_id, stream_id, family, direction, rx_rt_ns // 1_000_000_000)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Second()
            self._sessions_seen.add(session_id)
        bucket.rx += 1
        bucket.bytes += size

    def add_samples(
        self, *, session_id: int, stream_id: int, family: str, samples: list[Sample]
    ) -> None:
        for sample in samples:
            self.add(
                session_id=session_id,
                stream_id=stream_id,
                family=family,
                direction="up",
                rx_rt_ns=sample.rx_rt_ns,
                size=sample.size,
            )

    def note_ring_drop(
        self, *, session_id: int, stream_id: int, family: str, rx_rt_ns: int
    ) -> None:
        key = (session_id, stream_id, family, "up", rx_rt_ns // 1_000_000_000)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Second()
        bucket.ring_delta += 1

    def flush(self, *, before_s: int | None = None) -> int:
        # One second of grace by default: a sample can sit in the ring for up to one drain interval,
        # and flushing the second it belongs to first would emit an incomplete row (the upsert makes
        # that additive rather than destructive, and this keeps it from happening at all).
        cutoff = before_s if before_s is not None else int(time.time()) - 1
        finished = [k for k in self._buckets if k[4] < cutoff]
        for key in finished:
            session_id, stream_id, family, direction, second = key
            bucket = self._buckets.pop(key)
            self.writer.submit(
                *q_insert_bucket(
                    row={
                        "session_id": session_id,
                        "stream_id": stream_id,
                        "direction": direction,
                        "family": family,
                        "bucket_ts": second,
                        "rx": bucket.rx,
                        "expected": 0,
                        "ring_dropped": bucket.ring_delta,
                        "mode_measured": 1 if bucket.rx or bucket.ring_delta else 0,
                    }
                )
            )
        self.rows_written += len(finished)
        return len(finished)

    def pending(self) -> dict[str, int]:
        return {
            "pending_seconds": len(self._buckets),
            "pending_rx": sum(b.rx for b in self._buckets.values()),
            "rows_written": self.rows_written,
            "sessions_seen": len(self._sessions_seen),
        }


@dataclass(slots=True)
class _InstrumentSecond:
    rxq_dropped: int = 0
    ring_dropped: int = 0
    observations: int = 0


@dataclass(slots=True)
class InstrumentLedger:
    """Per-family, per-second record of the instrument's own drops.

    This is the table the integrity veto reads. Its presence is why a gap cannot be reported as path
    loss while our own socket was overflowing.
    """

    writer: Any
    rx_clock_source: str = "unknown"
    rxq_available: bool = False
    _seconds: dict[tuple[str, int], _InstrumentSecond] = field(default_factory=dict)
    rows_written: int = 0

    def note_rxq(self, *, family: str, rx_rt_ns: int, delta: int) -> None:
        if not delta:
            return
        key = (family, rx_rt_ns // 1_000_000_000)
        entry = self._seconds.setdefault(key, _InstrumentSecond())
        entry.rxq_dropped += delta

    def note_ring_drop(self, *, family: str, rx_rt_ns: int) -> None:
        key = (family, rx_rt_ns // 1_000_000_000)
        entry = self._seconds.setdefault(key, _InstrumentSecond())
        entry.ring_dropped += 1

    def note_observation(self, *, family: str, rx_rt_ns: int) -> None:
        key = (family, rx_rt_ns // 1_000_000_000)
        entry = self._seconds.setdefault(key, _InstrumentSecond())
        entry.observations += 1

    def flush(self, *, before_s: int | None = None) -> int:
        cutoff = before_s if before_s is not None else int(time.time())
        finished = [k for k in self._seconds if k[1] < cutoff]
        for key in finished:
            family, second = key
            entry = self._seconds.pop(key)
            self.writer.submit(
                *q_insert_instrument_sample(
                    family=family,
                    bucket_ts=second,
                    rxq_dropped=entry.rxq_dropped,
                    ring_dropped=entry.ring_dropped,
                    observations=entry.observations,
                    rx_clock_source=self.rx_clock_source,
                    rxq_available=self.rxq_available,
                )
            )
        self.rows_written += len(finished)
        return len(finished)

    def totals(self) -> dict[str, Any]:
        return {
            "rx_clock_source": self.rx_clock_source,
            "rxq_available": self.rxq_available,
            "pending_seconds": len(self._seconds),
            "pending_rxq": sum(s.rxq_dropped for s in self._seconds.values()),
            "rows_written": self.rows_written,
        }
