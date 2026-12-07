"""Source-tuple pinning (plan §4.2, §8.2).

The first authenticated packet of a stream pins ``(src_ip, src_port)``. Everything after that is
compared against the pin:

* a match is normal;
* a change **outside** a T3 pause window is ``source_change``, is refused for downlink, and is
  reported as an event — port rebinding is precisely what T3 is trying to observe, so it must be
  visible rather than silently accepted;
* a change inside an expected pause window is still recorded, because the whole question is whether
  the mapping survived.

Pinning per ``family`` is not optional: the v4 and v6 tuples are different addresses by definition,
and collapsing them would make every packet look like a source change.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(slots=True)
class Pin:
    session_id: int
    stream_id: int
    family: str
    src_ip: str
    src_port: int
    pinned_at: float = field(default_factory=time.time)
    source_change: int = 0
    last_change_at: float | None = None


@dataclass(slots=True)
class PinResult:
    verdict: str          # 'new' | 'match' | 'changed'
    pin: Pin
    paused: bool = False  # whether the change fell inside an expected pause window


class PinTable:
    """Per-stream pins, keyed by ``(session_id, stream_id, family)``."""

    def __init__(self) -> None:
        self._pins: dict[tuple[int, int, str], Pin] = {}
        self._pause_windows: dict[tuple[int, int, str], list[tuple[float, float]]] = {}

    def register_pause(self, session_id: int, stream_id: int, family: str,
                       start: float, end: float) -> None:
        """Declare an expected pause (a T3 mapping window) so a change inside it is not a surprise."""
        self._pause_windows.setdefault((session_id, stream_id, family), []).append((start, end))

    def in_pause(self, session_id: int, stream_id: int, family: str,
                 now: float | None = None) -> bool:
        now = now or time.time()
        windows = self._pause_windows.get((session_id, stream_id, family))
        if not windows:
            return False
        return any(start <= now <= end for start, end in windows)

    def observe(
        self,
        *,
        session_id: int,
        stream_id: int,
        family: str,
        src_ip: str,
        src_port: int,
        now: float | None = None,
    ) -> PinResult:
        now = now or time.time()
        key = (session_id, stream_id, family)
        pin = self._pins.get(key)
        if pin is None:
            pin = self._pins[key] = Pin(
                session_id=session_id,
                stream_id=stream_id,
                family=family,
                src_ip=src_ip,
                src_port=src_port,
                pinned_at=now,
            )
            return PinResult(verdict="new", pin=pin)

        if pin.src_ip == src_ip and pin.src_port == src_port:
            return PinResult(verdict="match", pin=pin)

        paused = self.in_pause(session_id, stream_id, family, now)
        pin.source_change += 1
        pin.last_change_at = now
        # Deliberately do NOT adopt the new tuple. Downlink goes only to the pinned tuple; a
        # rebind has to be re-registered so the operator sees it as an event, not a silent switch.
        return PinResult(verdict="changed", pin=pin, paused=paused)

    def get(self, session_id: int, stream_id: int, family: str) -> Pin | None:
        return self._pins.get((session_id, stream_id, family))

    def pins_for(self, session_id: int) -> list[Pin]:
        return [p for k, p in self._pins.items() if k[0] == session_id]

    def forget_session(self, session_id: int) -> int:
        keys = [k for k in self._pins if k[0] == session_id]
        for key in keys:
            del self._pins[key]
        for key in [k for k in self._pause_windows if k[0] == session_id]:
            del self._pause_windows[key]
        return len(keys)

    def __len__(self) -> int:
        return len(self._pins)
