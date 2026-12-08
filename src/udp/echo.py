"""The downlink: turning accepted datagrams into ECHO replies.

Why this is a separate module and not a few lines in the receive loop:

* The receive callback promises to do **no I/O** (`receiver.py` module docstring, plan §8.5). That
  promise is what makes `accepted` mean "we have it" rather than "we tried". Echo therefore lives
  behind a bounded queue, and its drops are counted separately so a missing reply can never be
  mistaken for a missing request.
* The reply must leave from **the same socket** the request arrived on. A NAT only lets a reply back
  through the mapping the client created; a second socket bound to the same port would need
  `SO_REUSEPORT`, which load-balances *incoming* datagrams between the sockets — half the
  measurement would land on a socket nobody reads. So `attach()` takes the already-bound sockets.

The three counters answer three different questions, and collapsing them would hide the finding:

* ``echo_tx``         — replies actually sent.
* ``echo_tx_dropped`` — we could not keep up (queue full). A client-visible gap that is *ours*.
* ``echo_suppressed`` — we chose not to send: policy `none`, or a payload too large to echo.
"""

from __future__ import annotations

import logging
import socket
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from src.services.ratelimit import TokenBucket
from src.udp.protocol import (
    Oversize,
    Packet,
    encode,
    make_echo,
)

log = logging.getLogger("connectiondoctor.echo")

DEFAULT_MAX_HZ = 200.0
DEFAULT_QUEUE = 4096
DEFAULT_DRAIN_BUDGET = 256


@dataclass(slots=True)
class _Job:
    """One queued reply: the *already authenticated* packet plus where to send it.

    Holding the decoded ``Packet`` rather than the raw bytes means the reply is built by
    ``protocol.make_echo`` — the one implementation of "a reply is the same packet plus a trailer" —
    so there is no second wire format to drift.
    """

    family: str
    addr: tuple
    pkt: Packet
    key: bytes
    rx_rt_ns: int
    arrival_index: int


class EchoSender:
    """Bounded, rate-limited ECHO replies over the sockets the ingest path already owns."""

    def __init__(
        self,
        *,
        state: Any,
        max_hz: float = DEFAULT_MAX_HZ,
        queue_max: int = DEFAULT_QUEUE,
        drain_budget: int = DEFAULT_DRAIN_BUDGET,
    ) -> None:
        self.state = state
        self.max_hz = float(max_hz)
        self.queue_max = int(queue_max)
        self.drain_budget = int(drain_budget)
        self._queue: deque[_Job] = deque()
        self._sockets: dict[str, socket.socket] = {}
        # Burst = one second's worth. A fixed floor of 50 would have let a 10 Hz ceiling emit 50
        # replies back to back, i.e. a ceiling that permits 5x its own rate is not a ceiling.
        # ONE BUCKET PER FAMILY. The setting documents "per family", and a single shared bucket meant
        # two families at 180 Hz (360 replies/s) were cut to 200/s combined: v4 received ~60% of its
        # echoes and the analyser would have reported downlink silence that was entirely our own
        # throttle. A ceiling must apply to the thing it is described as applying to.
        self._buckets: dict[str, TokenBucket] = {}
        self._arrival = 0
        self.closed = False
        self.stats = {
            "echo_offered": 0,
            "echo_tx": 0,
            "echo_tx_dropped": 0,
            "echo_suppressed": 0,
            "echo_throttled": 0,
            "echo_oversize": 0,
            "echo_errors": 0,
        }

    # -- wiring ----------------------------------------------------------------
    def attach(self, family: str, sock: socket.socket) -> None:
        """Register the socket bound by the receiver for this family. Never binds its own."""
        self._sockets[family] = sock

    def detach_all(self) -> None:
        self._sockets.clear()

    def close(self) -> None:
        """Stop sending and drop anything queued: a stopped session gets no replies."""
        self.closed = True
        dropped = len(self._queue)
        if dropped:
            self.stats["echo_tx_dropped"] += dropped
            self.state.incr("echo_tx_dropped", dropped)
        self._queue.clear()

    @property
    def depth(self) -> int:
        return len(self._queue)

    # -- the hand-off from the receive path -----------------------------------
    def offer(
        self,
        *,
        family: str,
        addr: tuple,
        pkt: Packet,
        key: bytes,
        rx_rt_ns: int,
    ) -> None:
        """Queue a reply. No syscall, no allocation beyond the queue slot.

        Called from the receive path, which is why it must never raise and never block.
        """
        if self.closed:
            return
        self._arrival = (self._arrival + 1) & 0xFFFFFFFF
        self.stats["echo_offered"] += 1
        if len(self._queue) >= self.queue_max:
            self.stats["echo_tx_dropped"] += 1
            self.state.incr("echo_tx_dropped")
            return
        self._queue.append(
            _Job(
                family=family,
                addr=addr,
                pkt=pkt,
                key=key,
                rx_rt_ns=rx_rt_ns,
                arrival_index=self._arrival,
            )
        )

    def suppress(self) -> None:
        """Policy said no. Counted so "no echo configured" is distinguishable from "echo lost"."""
        self.stats["echo_suppressed"] += 1
        self.state.incr("echo_suppressed")

    # -- the send path ---------------------------------------------------------
    def drain(self, budget: int | None = None, *, now_ns: int | None = None) -> int:
        """Send up to ``budget`` queued replies. Returns the number sent.

        Called from the receive loop after handling, and by the threaded mode's per-iteration
        hook, so replies trail requests by at most one iteration.
        """
        if self.closed:
            return 0
        limit = self.drain_budget if budget is None else budget
        sent = 0
        while sent < limit and self._queue:
            family = self._queue[0].family
            bucket = self._buckets.get(family)
            if bucket is None:
                bucket = TokenBucket(rate=self.max_hz, burst=max(self.max_hz, 1.0))
                self._buckets[family] = bucket
            if not bucket.allow():
                # Rate-limited, not lost: the remainder stays queued, and the queue bound above is
                # what turns sustained overload into a *counted* drop. Counted here too, because a
                # silent throttle is indistinguishable from downlink loss at the client.
                self.stats["echo_throttled"] += 1
                self.state.incr("echo_throttled")
                break
            job = self._queue.popleft()
            sock = self._sockets.get(job.family)
            if sock is None:
                self.stats["echo_errors"] += 1
                self.state.incr("echo_errors")
                continue
            # rx_rt_ns and tx_rt_ns must come from the *same* clock (CLOCK_REALTIME from the
            # kernel RX timestamp), or the trailer's hold time would be meaningless.
            tx_ns = time.time_ns() if now_ns is None else now_ns
            try:
                reply = make_echo(
                    job.pkt,
                    arrival_index=job.arrival_index,
                    rx_rt_ns=job.rx_rt_ns,
                    tx_rt_ns=tx_ns,
                )
                wire = encode(reply, job.key)
            except Oversize:
                # A 1160 B payload cannot grow by 24 B inside a 1200 B datagram. Refusing is the
                # honest answer: a fragmented reply would measure the wrong thing.
                self.stats["echo_oversize"] += 1
                self.stats["echo_suppressed"] += 1
                self.state.incr("echo_oversize")
                self.state.incr("echo_suppressed")
                continue
            except ValueError:
                self.stats["echo_errors"] += 1
                self.state.incr("echo_errors")
                continue
            try:
                sock.sendto(wire, job.addr)
            except OSError as exc:
                # A vanished client is normal traffic, not a server fault: count and move on.
                self.stats["echo_errors"] += 1
                self.state.incr("echo_errors")
                log.debug("echo sendto failed for %s: %s", job.addr, exc)
                continue
            self.stats["echo_tx"] += 1
            self.state.incr("echo_tx")
            sent += 1
        return sent

    def report(self) -> dict[str, Any]:
        return {
            "families": sorted(self._sockets),
            "queue_depth": self.depth,
            "queue_max": self.queue_max,
            "max_hz": self.max_hz,
            "closed": self.closed,
            **self.stats,
        }
