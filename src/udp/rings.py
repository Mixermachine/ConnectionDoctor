"""Bounded per-stream rings between the receive callback and the analysis task.

The receive callback must not analyse: parsing, attribution and SQLite work in the callback would
put the instrument's own scheduling into the measurement. So the callback appends a tiny immutable
record and returns, and a 200 ms task drains.

The ring is *bounded* and its overflow is counted, because an unbounded queue turns an instrument
stall into a memory failure and an uncounted drop turns it into a false network verdict. Both are
worse than saying "the instrument could not keep up".
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

DEFAULT_RING_CAPACITY = 4096


@dataclass(frozen=True, slots=True)
class Sample:
    """Everything the analysis needs, captured at receive time (never read later from the wire)."""

    seq: int
    rx_rt_ns: int
    rx_mono_ns: int
    send_ts_ns: int
    size: int
    flags: int
    nonce: int
    msg_type: int


class StreamRing:
    __slots__ = ("samples", "capacity", "dropped", "total")

    def __init__(self, capacity: int = DEFAULT_RING_CAPACITY) -> None:
        self.samples: deque[Sample] = deque()
        self.capacity = capacity
        self.dropped = 0
        self.total = 0

    def append(self, sample: Sample) -> bool:
        self.total += 1
        if len(self.samples) >= self.capacity:
            self.dropped += 1
            return False
        self.samples.append(sample)
        return True

    def drain(self) -> list[Sample]:
        if not self.samples:
            return []
        drained = list(self.samples)
        self.samples.clear()
        return drained

    def __len__(self) -> int:
        return len(self.samples)


class RingSet:
    """Rings keyed by ``(session_id, stream_id, family)``; directions are implicit (uplink only)."""

    def __init__(self, capacity: int = DEFAULT_RING_CAPACITY) -> None:
        self.capacity = capacity
        self._rings: dict[tuple[int, int, str], StreamRing] = {}
        self.ring_dropped = 0

    def append(self, session_id: int, stream_id: int, family: str, sample: Sample) -> bool:
        """Append one sample. Returns False when the ring was full and the sample was dropped."""
        key = (session_id, stream_id, family)
        ring = self._rings.get(key)
        if ring is None:
            ring = self._rings[key] = StreamRing(self.capacity)
        if not ring.append(sample):
            self.ring_dropped += 1
            return False
        return True

    def drain_all(self) -> list[tuple[tuple[int, int, str], list[Sample]]]:
        out: list[tuple[tuple[int, int, str], list[Sample]]] = []
        for key, ring in self._rings.items():
            batch = ring.drain()
            if batch:
                out.append((key, batch))
        return out

    @property
    def rings(self) -> dict[tuple[int, int, str], StreamRing]:
        return self._rings

    def depth(self) -> int:
        return sum(len(r) for r in self._rings.values())

    def dropped_for(self, session_id: int, stream_id: int, family: str) -> int:
        ring = self._rings.get((session_id, stream_id, family))
        return ring.dropped if ring else 0

    def drain_session(self, session_id: int) -> list[tuple[tuple[int, int, str], list[Sample]]]:
        """Remove and return every pending sample for one session.

        Exists so that ending a session cannot discard measurements that were already received:
        the ring is a 200 ms buffer, and everything in it is evidence.
        """
        drained: list[tuple[tuple[int, int, str], list[Sample]]] = []
        for key in [k for k in self._rings if k[0] == session_id]:
            batch = self._rings[key].drain()
            if batch:
                drained.append((key, batch))
        return drained

    def forget_session(self, session_id: int) -> int:
        keys = [k for k in self._rings if k[0] == session_id]
        dropped = sum(self._rings[k].dropped for k in keys)
        for key in keys:
            del self._rings[key]
        return dropped
