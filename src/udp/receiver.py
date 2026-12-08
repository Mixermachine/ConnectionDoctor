"""The ingest path: sockets → authenticity → pinning → rings. Nothing else happens here.

Ordering is the security design (plan §8.5), so it is fixed:

1. **Length, magic, version, type** — a cheap comparison, no session touched.
2. **Session lookup** by ``session_id`` — an unknown id costs one dict miss.
3. **MAC verification** — the first cryptographic step, and the gate for everything after it.
4. **Replay window** — per ``stream_id`` and family lane.
5. **Admission** — the session must still be active; a killed session takes no traffic.
6. **Pinning** — a changed source tuple never receives downlink.
7. **pps bucket** — per stream, so one stream cannot starve the process.
8. **Ring append** — bounded, and its overflow is counted.

The callback does no I/O, no SQLite, no logging per packet, and no echo: the echo path is a separate
concern that must be able to prove its own drops (Phase 4a).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from src.analysis.gaps import SequenceTracker
from src.udp.protocol import (
    ProtocolError,
    ReplayVerdict,
    ReplayWindow,
    decode,
    peek,
)
from src.udp.rings import RingSet, Sample
from src.udp.rx import CumulativeCounter, ReceiveInstruments, RxSocket, RxTooLarge

log = logging.getLogger("connectiondoctor.receiver")

DIRECTION_UP = "up"


@dataclass
class IngestStats:
    datagrams: int = 0
    accepted: int = 0
    rejected_protocol: int = 0
    unknown_session: int = 0
    inactive_session: int = 0
    bad_mac: int = 0
    replay_duplicate: int = 0
    replay_too_old: int = 0
    source_change: int = 0
    rate_limited: int = 0
    unknown_stream: int = 0
    family_mismatch: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "datagrams": self.datagrams,
            "accepted": self.accepted,
            "rejected_protocol": self.rejected_protocol,
            "unknown_session": self.unknown_session,
            "inactive_session": self.inactive_session,
            "bad_mac": self.bad_mac,
            "replay_duplicate": self.replay_duplicate,
            "replay_too_old": self.replay_too_old,
            "source_change": self.source_change,
            "rate_limited": self.rate_limited,
            "unknown_stream": self.unknown_stream,
            "family_mismatch": self.family_mismatch,
        }


@dataclass
class _SessionIngest:
    key: bytes
    replay: ReplayWindow
    pps: dict[int, Any] = field(default_factory=dict)
    # The issued shape: every (stream_id, family) this session may use.
    stream_ids: set[int] = field(default_factory=set)
    allowed: set[tuple[int, str]] = field(default_factory=set)
    # Nominal packet spacing and mode name per stream, so gap detection and its threshold come from
    # the plan the server issued rather than from a guess in the hot path.
    spacing_ns: dict[int, int] = field(default_factory=dict)
    mode_names: dict[int, str] = field(default_factory=dict)


class Ingest:
    """Authenticates datagrams and hands accepted samples to the rings."""

    def __init__(
        self,
        *,
        service: Any,
        rings: RingSet,
        pins: Any,
        counters: Any,
        state: Any,
        ledger: Any | None = None,
        replay_window: int = 4096,
        on_source_change: Callable[..., None] | None = None,
        echo: Any | None = None,
    ) -> None:
        self.service = service
        self.rings = rings
        self._gap_trackers: dict[tuple[int, int, str], SequenceTracker] = {}
        self.pins = pins
        self.counters = counters
        self.state = state
        self.ledger = ledger
        self.replay_window_size = replay_window
        self.on_source_change = on_source_change
        self.echo = echo
        self.stats = IngestStats()
        self._sessions: dict[int, _SessionIngest] = {}
        self.instruments: dict[str, ReceiveInstruments] = {}

    # -- session bookkeeping ---------------------------------------------------
    def track(self, session) -> None:
        """Start accepting a session's packets (called when the key is issued)."""
        from src.services.ratelimit import TokenBucket

        entry = self._sessions.get(session.session_id)
        if entry is None:
            entry = _SessionIngest(
                key=session.key, replay=ReplayWindow(self.replay_window_size)
            )
            for stream_id, budget in session.pps_budget.items():
                entry.pps[stream_id] = TokenBucket(rate=budget, burst=max(budget, 50.0))
            # The shape this session was issued: which streams exist, and on which families.
            # Built once, so the hot path is two set lookups instead of a scan of the plan.
            entry.stream_ids = {plan.stream_id for plan in session.streams}
            entry.allowed = {
                (plan.stream_id, family)
                for plan in session.streams
                for family in plan.families
            }
            # Nominal spacing per stream, from the plan the server issued. The gap threshold is
            # derived from it (`max(100 ms, 3 x spacing)`), so a 1 Hz soak stream and a 180 Hz video
            # stream are not judged by the same millisecond count.
            entry.spacing_ns = {
                plan.stream_id: int(1e9 / max(float(plan.rate_hz or 1.0), 0.001))
                for plan in session.streams
            }
            entry.mode_names = {plan.stream_id: str(plan.name) for plan in session.streams}
            self._sessions[session.session_id] = entry

    # -- gap detection ---------------------------------------------------------
    def _track_gap(
        self, session_id: int, stream_id: int, family: str, seq: int, rx_rt_ns: int
    ) -> None:
        """Feed one arrival to its lane's tracker.

        Cheap by construction: arithmetic and a short list, no I/O, so the receive path is not
        slowed. The tracker's gaps are written at stop, off the hot path.

        Before this existed, `gap_events` was never written at all: the analyser could detect gaps in
        a fixture, and no real session ever produced one. A dashboard that says "0 gaps" about a table
        nobody fills is a claim the instrument had no right to make.
        """
        key = (session_id, stream_id, family)
        tracker = self._gap_trackers.get(key)
        if tracker is None:
            entry = self._sessions.get(session_id)
            spacing = (entry.spacing_ns.get(stream_id) if entry else None) or 1_000_000_000
            tracker = SequenceTracker(nominal_spacing_ns=int(spacing))
            self._gap_trackers[key] = tracker
        tracker.add(seq=seq, rx_rt_ns=rx_rt_ns)

    def take_gaps(self, session_id: int) -> list[dict[str, Any]]:
        """Remove and return this session's detected gaps, ready for `q_insert_gap`.

        Called when a session stops, so the rows are written once and the memory is released. Gaps
        are only what the tracker observed; nothing here is inferred from a missing count.
        """
        rows: list[dict[str, Any]] = []
        entry = self._sessions.get(session_id)
        for key in [k for k in self._gap_trackers if k[0] == session_id]:
            tracker = self._gap_trackers.pop(key)
            _, stream_id, family = key
            for gap in tracker.gaps:
                rows.append(
                    {
                        "session_id": session_id,
                        "stream_id": int(stream_id),
                        "direction": "up",
                        "family": str(family),
                        "mode_name": (
                            entry.mode_names.get(stream_id) if entry else None
                        ) or "unknown",
                        "start_ts": round(float(gap.start_ns) / 1e9, 6),
                        "end_ts": round(float(gap.end_ns) / 1e9, 6),
                        "duration_ms": gap.duration_ms,
                        "axis_a": "unattributed",
                        "confidence": "provisional",
                        "closed_by_late_packet": 1 if gap.closed_by_late_packet else 0,
                        "evidence": None,
                    }
                )
        return rows

    def untrack(self, session_id: int) -> None:
        self._sessions.pop(session_id, None)

    def forget_session(self, session_id: int) -> None:
        """Stop accepting a session's traffic **without losing what already arrived**.

        The ring is a 200 ms buffer. Deleting it with samples still inside silently discarded
        measurements that had already been received and counted as `accepted` — the kill switch
        destroyed evidence, which is precisely what plan §4.8 says it must not do. Anything pending
        is moved into the 1 Hz counters first.
        """
        for (sid, stream_id, family), samples in self.rings.drain_session(session_id):
            self.counters.add_samples(
                session_id=sid, stream_id=stream_id, family=family, samples=samples
            )
        self.untrack(session_id)
        self.rings.forget_session(session_id)

    # -- the hot path ----------------------------------------------------------
    def handle(
        self,
        data: bytes,
        addr: tuple,
        family: str,
        rx_rt_ns: int,
        cumulative_drops: int | None,
        *,
        rx_socket: RxSocket | None = None,
    ) -> None:
        self.stats.datagrams += 1

        # 0. Kernel drop accounting before anything else, so a drop cannot be attributed to a
        #    session that never saw the packet.
        if rx_socket is not None:
            instrument = self.instruments.setdefault(
                family,
                ReceiveInstruments(
                    family=family,
                    rx_clock_source=rx_socket.rx_clock_source,
                    rxq_available=rx_socket.rxq_available,
                    drops=CumulativeCounter(),
                    rcvbuf=rx_socket.rcvbuf,
                ),
            )
            self.ledger.rx_clock_source = rx_socket.rx_clock_source
            self.ledger.rxq_available = rx_socket.rxq_available
            self.ledger.note_observation(family=family, rx_rt_ns=rx_rt_ns)
            if cumulative_drops is not None:
                delta = instrument.drops.observe(cumulative_drops)
                if delta:
                    self.state.incr("rxq_dropped", delta)
                    self.ledger.note_rxq(family=family, rx_rt_ns=rx_rt_ns, delta=delta)

        # 1. Cheap header validation.
        try:
            head = peek(data)
        except ProtocolError as exc:
            self.stats.rejected_protocol += 1
            self.state.incr(f"reject_{exc.reason.replace('-', '_')}")
            return

        # 2. Session lookup. Unknown ids are counted, never allocated for.
        entry = self._sessions.get(head.session_id)
        if entry is None:
            self.stats.unknown_session += 1
            self.state.incr("unknown_session")
            return

        session = self.service.session(head.session_id)
        if session is None or session.state != "active":
            self.stats.inactive_session += 1
            self.state.incr("inactive_session")
            return

        # 3. Authenticity. Nothing downstream may run on an unauthenticated datagram.
        try:
            pkt = decode(data, entry.key)
        except ProtocolError as exc:
            if exc.reason == "bad-mac":
                self.stats.bad_mac += 1
            else:
                self.stats.rejected_protocol += 1
            self.state.incr(f"reject_{exc.reason.replace('-', '_')}")
            return

        # 4. Replay / reorder window. The lane is the family because seq is per stream+family.
        verdict = entry.replay.check(pkt.stream_id, pkt.seq, lane=family)
        if verdict is ReplayVerdict.DUPLICATE:
            self.stats.replay_duplicate += 1
            self.state.incr("replay_duplicate")
            return
        if verdict is ReplayVerdict.TOO_OLD:
            self.stats.replay_too_old += 1
            self.state.incr("replay_too_old")
            return

        # 4b. Shape. A datagram must name a stream this session was issued, on a family that stream
        #     declared. Without this:
        #       * a v6 datagram on a v4-only stream was counted under v6, which destroys the
        #         single-family cells -- they stop being controls and the v4/v6 differential is
        #         no longer interpretable;
        #       * an unallocated stream_id created a ring, inventing a phantom stream that inflates
        #         the session total and corrupts per-stream attribution.
        #     Rejected before pinning on purpose: a wrong-family packet must not create a pin that
        #     the downlink would then use.
        if (pkt.stream_id, family) not in entry.allowed:
            if pkt.stream_id not in entry.stream_ids:
                self.stats.unknown_stream += 1
                self.state.incr("unknown_stream")
            else:
                self.stats.family_mismatch += 1
                self.state.incr("family_mismatch")
            return

        # 5. Pinning: a changed tuple is an event, and never becomes the downlink destination.
        src_ip, src_port = addr[0], addr[1]
        pin = self.pins.observe(
            session_id=pkt.session_id,
            stream_id=pkt.stream_id,
            family=family,
            src_ip=src_ip,
            src_port=src_port,
        )
        if pin.verdict == "changed":
            self.stats.source_change += 1
            self.state.incr("source_change")
            if self.on_source_change is not None:
                self.on_source_change(pkt, pin)

        # 6. Per-stream pps budget.
        bucket = entry.pps.get(pkt.stream_id)
        if bucket is not None and not bucket.allow(now=time.monotonic()):
            self.stats.rate_limited += 1
            self.state.incr("rate_limited")
            return

        # 7. Ring append. Bounded; overflow is counted, and counted *twice on purpose*: once on the
        #    stream's bucket (so the affected second is identifiable) and once in the instrument
        #    ledger (so the integrity veto can see it without joining every stream).
        appended = self.rings.append(
            pkt.session_id,
            pkt.stream_id,
            family,
            Sample(
                seq=pkt.seq,
                rx_rt_ns=rx_rt_ns,
                rx_mono_ns=time.monotonic_ns(),
                send_ts_ns=pkt.send_ts_ns,
                size=pkt.wire_len,
                flags=pkt.flags,
                nonce=pkt.nonce,
                msg_type=int(pkt.msg_type),
            ),
        )
        if appended:
            self._track_gap(pkt.session_id, pkt.stream_id, family, pkt.seq, rx_rt_ns)
        if not appended:
            self.state.incr("ring_dropped")
            self.counters.note_ring_drop(
                session_id=pkt.session_id,
                stream_id=pkt.stream_id,
                family=family,
                rx_rt_ns=rx_rt_ns,
            )
            self.ledger.note_ring_drop(family=family, rx_rt_ns=rx_rt_ns)
        self.stats.accepted += 1
        self.state.incr("accepted_total")

        # 9. Close the loop, if this stream is echo-enabled. This is a *queue append*: no syscall,
        #    no allocation beyond one slot. The receive path's promise (no I/O) still holds, and
        #    the reply leaves from this very socket later, from the loop's drain step.
        if self.echo is not None and self.echo.closed is False:
            policy = _echo_policy_for(session, pkt.stream_id)
            if policy == "none":
                self.echo.suppress()
            else:
                self.echo.offer(
                    family=family,
                    addr=addr,
                    pkt=pkt,
                    key=entry.key,
                    rx_rt_ns=rx_rt_ns,
                )

    def session_report(self, session_id: int) -> dict[str, Any]:
        """What the server has actually observed for one session, per stream and family.

        This is the read-side of pinning: it is what lets a probe answer "did my packet arrive, and
        from which tuple" without reading logs, and it is what the client UI renders on its live
        screen (family status, source-change count).
        """
        streams: list[dict[str, Any]] = []
        for (sid, stream_id, family), ring in self.rings.rings.items():
            if sid != session_id:
                continue
            pin = self.pins.get(session_id, stream_id, family)
            streams.append(
                {
                    "stream_id": stream_id,
                    "family": family,
                    "rx_total": ring.total,
                    "ring_dropped": ring.dropped,
                    "pinned": (
                        {
                            "src_ip": pin.src_ip,
                            "src_port": pin.src_port,
                            "pinned_at": pin.pinned_at,
                            "source_change": pin.source_change,
                            "last_change_at": pin.last_change_at,
                        }
                        if pin
                        else None
                    ),
                }
            )
        streams.sort(key=lambda row: (row["stream_id"], row["family"]))
        return {
            "session_id": session_id,
            "streams": streams,
            "tracked": session_id in self._sessions,
        }

    def note_oversize(self) -> None:
        """A datagram the kernel refused to deliver because it exceeded the buffer."""
        self.stats.rejected_protocol += 1
        self.state.incr("reject_oversize")

    # -- reporting -------------------------------------------------------------
    def report(self) -> dict[str, Any]:
        return {
            **self.stats.as_dict(),
            "ring_dropped": self.rings.ring_dropped,
            "ring_depth": self.rings.depth(),
            "tracked_sessions": len(self._sessions),
            "instruments": [i.report() for i in self.instruments.values()],
        }

def _echo_policy_for(session: Any, stream_id: int) -> str:
    """Resolve a stream's echo policy. Unknown stream ⇒ no echo, never a guess."""
    for stream in getattr(session, "streams", ()) or ():
        if stream.stream_id == stream_id:
            return stream.echo_policy or "all"
    return "none"


class ReceiverLoop:
    """Owns the sockets, the readiness callbacks, and the drain loop.

    Two modes, chosen at runtime:

    * ``selector`` — ``loop.add_reader`` on a selector-based loop. This is the deployment path and
      the only one that keeps everything on the event loop.
    * ``thread`` — one blocking receive thread per socket. It exists because Windows' proactor loop
      cannot ``add_reader`` at all, and the development box is Windows. The callback it invokes is
      written to be thread-safe (no awaits, one queue append), so the measurement path is the same.
    """

    def __init__(
        self,
        *,
        ingest: Ingest,
        host: str,
        port: int,
        v6_enabled: bool = True,
        mode: str = "auto",
        rcvbuf: int | None = None,
        echo: Any | None = None,
    ) -> None:
        self.ingest = ingest
        self.echo = echo
        self.host = host
        self.port = port
        self.v6_enabled = v6_enabled
        self.rcvbuf = rcvbuf
        self.requested_mode = mode
        self.mode = "unstarted"
        self.sockets: list[RxSocket] = []
        self._loop = None
        self._threads: list = []
        self._stop = None
        self.datagrams = 0
        self.drain_calls = 0
        self.max_drain_per_call = 0

    def start(self) -> None:
        import asyncio
        import socket as _socket
        import threading

        self._loop = asyncio.get_running_loop()
        v4 = RxSocket(_socket.AF_INET, self.host, self.port, rcvbuf=self.rcvbuf)
        self.sockets.append(v4)
        if self.v6_enabled:
            try:
                self.sockets.append(
                    RxSocket(_socket.AF_INET6, "::", self.port, rcvbuf=self.rcvbuf)
                )
            except OSError as exc:
                log.warning("IPv6 UDP socket unavailable: %s", exc)

        # The echo sender borrows these exact sockets: same source port, no second bind, and no
        # SO_REUSEPORT (which would split *incoming* datagrams with a socket nobody reads).
        if self.echo is not None:
            for rx in self.sockets:
                self.echo.attach(rx.family_name, rx.sock)

        for rx in self.sockets:
            self.ingest.instruments.setdefault(
                rx.family_name,
                ReceiveInstruments(
                    family=rx.family_name,
                    rx_clock_source=rx.rx_clock_source,
                    rxq_available=rx.rxq_available,
                    drops=CumulativeCounter(),
                    rcvbuf=rx.rcvbuf,
                ),
            )

        use_selector = self.requested_mode in ("auto", "selector")
        if use_selector:
            try:
                for rx in self.sockets:
                    self._loop.add_reader(rx.fileno, self._on_readable, rx)
                self.mode = "selector"
            except (NotImplementedError, RuntimeError, ValueError) as exc:
                if self.requested_mode == "selector":
                    raise
                log.info("add_reader unavailable (%s); using receive threads", exc or type(exc).__name__)
                use_selector = False

        if not use_selector:
            self.mode = "thread"
            self._stop = threading.Event()
            for rx in self.sockets:
                rx.sock.setblocking(True)
                rx.sock.settimeout(0.25)
                thread = threading.Thread(
                    target=self._thread_loop, args=(rx,), name=f"cd-rx-{rx.family_name}", daemon=True
                )
                thread.start()
                self._threads.append(thread)

        log.info(
            "UDP ingest on :%d (%s, %s mode); rx timestamps: %s; drop counter: %s",
            self.port,
            ",".join(r.family_name for r in self.sockets),
            self.mode,
            "/".join(r.rx_clock_source for r in self.sockets),
            "/".join("SO_RXQ_OVFL" if r.rxq_available else "unavailable" for r in self.sockets),
        )

    def _thread_loop(self, rx: RxSocket) -> None:
        import socket as _socket

        assert self._stop is not None
        while not self._stop.is_set():
            try:
                data, addr, rx_rt_ns, cum = rx.recv()
            except _socket.timeout:
                continue
            except RxTooLarge:
                self.ingest.note_oversize()
                continue
            except OSError as exc:
                if self._stop.is_set():
                    return
                log.warning("receive error on %s: %s", rx.family_name, exc)
                continue
            self.datagrams += 1
            self.ingest.handle(data, addr, rx.family_name, rx_rt_ns, cum, rx_socket=rx)
            self._drain_echo()

    def _drain_echo(self) -> None:
        if self.echo is not None:
            self.echo.drain()

    def _on_readable(self, rx: RxSocket) -> None:
        """Drain until EAGAIN. Called from the event loop, never from a thread."""
        self.drain_calls += 1
        drained = 0
        while True:
            try:
                data, addr, rx_rt_ns, cum = rx.recv()
            except (BlockingIOError, InterruptedError):
                break
            except RxTooLarge:
                self.ingest.note_oversize()
                continue
            except OSError as exc:
                log.warning("receive error on %s: %s", rx.family_name, exc)
                break
            self.datagrams += 1
            drained += 1
            self.ingest.handle(data, addr, rx.family_name, rx_rt_ns, cum, rx_socket=rx)
        self.max_drain_per_call = max(self.max_drain_per_call, drained)
        # Replies trail requests by microseconds, on the same socket, after the batch -- never
        # interleaved with receiving, so the ingest ordering above is untouched.
        self._drain_echo()

    def pump(self, timeout: float = 0.0) -> int:
        """Drain every socket synchronously. Used by tests and by the threaded mode's safety net."""
        drained = 0
        for rx in self.sockets:
            while True:
                try:
                    data, addr, rx_rt_ns, cum = rx.recv()
                except RxTooLarge:
                    self.ingest.note_oversize()
                    continue
                except (BlockingIOError, InterruptedError, OSError):
                    break
                drained += 1
                self.datagrams += 1
                self.ingest.handle(data, addr, rx.family_name, rx_rt_ns, cum, rx_socket=rx)
        self._drain_echo()
        return drained

    def stop(self) -> None:
        if self.echo is not None:
            # A stopped session gets no replies; anything queued is counted, not silently lost.
            self.echo.close()
            self.echo.detach_all()
        if self._stop is not None:
            self._stop.set()
        if self._loop is not None and self.mode == "selector":
            for rx in self.sockets:
                try:
                    self._loop.remove_reader(rx.fileno)
                except Exception:  # pragma: no cover
                    pass
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._threads = []
        for rx in self.sockets:
            rx.close()
        self.sockets = []

    def report(self) -> dict[str, Any]:
        return {
            # Which receive path is actually running: `selector` is the deployment path, `thread` is
            # the Windows fallback. Reporting it beats letting an operator guess from the platform.
            "mode": self.mode,
            "sockets": [
                {
                    "family": r.family_name,
                    "rx_clock_source": r.rx_clock_source,
                    "rxq_available": r.rxq_available,
                    "rcvbuf_bytes": r.rcvbuf,
                }
                for r in self.sockets
            ],
            "datagrams": self.datagrams,
            "drain_calls": self.drain_calls,
            "max_drain_per_call": self.max_drain_per_call,
            # The downlink's own counters. Without them /api/status cannot distinguish "no echo was
            # configured" from "echo is failing", and the status page would imply the return path
            # was checked when it was never exercised.
            "echo": self.echo.report() if self.echo is not None else None,
        }
