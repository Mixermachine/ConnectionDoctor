"""The measurement client the matrix runs. Operator tooling, not the shipped agent.

Three properties this file exists to guarantee, because each one has already caused a wrong
conclusion somewhere in this project's short history:

1. **Strict family binding.** A `v4-only` cell must have no v6 socket at all. "Fell back to v4" and
   "v6 is clean" are indistinguishable if the client is allowed to choose at runtime.
2. **A client-side stall is recorded as a client-side stall.** Every send carries a `monotonic_ns`.
   If this process is descheduled or the laptop suspends, the pacer notices a jump larger than the
   tolerance and writes a `stall` record. The analyser then excludes that window — our own sleep
   must never be filed as path loss.
3. **The ledger is append-only JSONL, flushed as it goes.** A crash mid-cell must leave a usable
   partial record; a run whose evidence lives only in memory is a run that has to be repeated.

The echo path is measured on the same socket that sends, so the reply arrives at the tuple the
server saw. RTT is computed from the client's own monotonic clock, minus the server's `hold_us`,
so it does not depend on clock agreement between the two machines.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from src.udp.protocol import Packet, MsgType, ProtocolError, decode, encode

FAMILY_AF = {"v4": socket.AF_INET, "v6": socket.AF_INET6}

# A send that is late by more than this is recorded as a client-side stall rather than quietly
# absorbed. 250 ms is ~12 missed audio frames: large enough to never fire from normal jitter,
# small enough that a suspend or a GC pause cannot hide inside it.
STALL_THRESHOLD_S = 0.25


@dataclass(slots=True)
class StreamSpec:
    stream_id: int
    name: str
    families: tuple[str, ...]
    rate_hz: float
    pkt_size: int
    echo_policy: str = "all"

    @property
    def echo_enabled(self) -> bool:
        return self.echo_policy != "none"


@dataclass(slots=True)
class CellSpec:
    """One 10-minute window. `families` is the cell's control variable, not a suggestion."""

    cell_id: str
    mode: str
    families: tuple[str, ...] = ("v4", "v6")
    duration_s: int = 600
    rate_hz: float = 50.0
    pkt_size: int = 160
    echo_policy: str = "all"
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.families:
            raise ValueError("a cell must name at least one family")
        unknown = [f for f in self.families if f not in FAMILY_AF]
        if unknown:
            raise ValueError(f"unknown families: {unknown}")
        if self.duration_s <= 0:
            raise ValueError("duration must be positive")
        if self.rate_hz <= 0:
            raise ValueError("rate must be positive")


@dataclass
class Ledger:
    """Append-only JSONL. One line per event, flushed on a cadence that survives a kill -9."""

    path: str
    flush_every: int = 200
    _fh: Any = field(default=None, repr=False)
    _pending: int = field(default=0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    lines: int = 0

    def __enter__(self) -> "Ledger":
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8", newline="\n")
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def write(self, record: dict[str, Any]) -> None:
        if self._fh is None:
            raise RuntimeError("ledger is not open")
        line = json.dumps(record, separators=(",", ":"), sort_keys=True)
        with self._lock:
            self._fh.write(line + "\n")
            self.lines += 1
            self._pending += 1
            if self._pending >= self.flush_every:
                self._fh.flush()
                self._pending = 0

    def close(self) -> None:
        if self._fh is not None:
            # A closing marker is what distinguishes "finished" from "was killed". Without it, an
            # abrupt death and a clean stop produce identical files, and the ladder cannot tell
            # `insufficient-attribution` from `path`.
            try:
                self.write({"t": "close", "mono_ns": time.monotonic_ns(), "lines": self.lines})
            except Exception:
                pass
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None


def describe_local_address(family: str, target: str) -> dict[str, Any]:
    """Which local address (and, if we can prove it, which interface) a family would use.

    The interface name matters because the owner's vantage point is Wi-Fi: a result that cannot say
    "this was measured over WLAN" cannot be compared with a wired run later. `psutil` is optional,
    and when it is absent the answer is `null` with a reason rather than a guess.
    """
    af = FAMILY_AF[family]
    probe = socket.socket(af, socket.SOCK_DGRAM)
    try:
        probe.connect((target, 9))
        src = probe.getsockname()[0]
    except OSError as exc:
        return {"family": family, "src_ip": None, "iface": None, "iface_reason": str(exc)}
    finally:
        probe.close()

    iface, reason = None, None
    try:
        import psutil  # optional

        for name, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if addr.address == src:
                    iface = name
                    break
            if iface:
                break
    except ImportError:
        reason = "psutil not installed"
    except Exception as exc:  # pragma: no cover - platform dependent
        reason = f"psutil failed: {exc}"
    return {"family": family, "src_ip": src, "iface": iface, "iface_reason": reason}


class FamilyChannel:
    """One socket per family: sends and receives echoes, so the reply lands on the same tuple."""

    def __init__(self, family: str, sock: socket.socket) -> None:
        self.family = family
        self.sock = sock
        self.sent = 0
        self.bytes_sent = 0
        self.echoes = 0
        self.echo_bad_mac = 0
        self.echo_unknown = 0
        self.echo_errors = 0
        self.send_errors = 0
        self._outstanding: dict[tuple[int, int], int] = {}
        self._lock = threading.Lock()

    @classmethod
    def open(cls, family: str, host: str, port: int, *, rcvbuf: int = 1 << 20) -> "FamilyChannel":
        af = FAMILY_AF[family]
        sock = socket.socket(af, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        except OSError:
            pass
        sock.connect((host, port))  # fixes the source port and filters to this peer
        sock.settimeout(0.2)
        return cls(family, sock)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def note_sent(self, stream_id: int, seq: int, mono_ns: int, nbytes: int) -> None:
        with self._lock:
            self._outstanding[(stream_id, seq)] = mono_ns
            self.sent += 1
            self.bytes_sent += nbytes

    def take_outstanding(self, stream_id: int, seq: int) -> int | None:
        with self._lock:
            return self._outstanding.pop((stream_id, seq), None)

    def outstanding(self) -> int:
        with self._lock:
            return len(self._outstanding)


class MatrixClient:
    """Sends one cell's traffic and records what happened, locally and on the wire."""

    def __init__(
        self,
        *,
        key: bytes,
        streams: Iterable[StreamSpec],
        host: str,
        port: int,
        ledger: Ledger,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        mono_ns: Callable[[], int] = time.monotonic_ns,
        wall_ns: Callable[[], int] = time.time_ns,
        stall_threshold_s: float = STALL_THRESHOLD_S,
    ) -> None:
        self.key = key
        self.streams = list(streams)
        self.host = host
        self.port = port
        self.ledger = ledger
        self.clock = clock
        self.sleeper = sleeper
        self.mono_ns = mono_ns
        self.wall_ns = wall_ns
        self.stall_threshold_s = stall_threshold_s
        self.channels: dict[str, FamilyChannel] = {}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.seq: dict[tuple[int, str], int] = {}
        # Last moment this process proved it was running. Anchored here, not inside a loop, so a
        # suspend between construction and the first send is still visible. Concurrent float
        # assignment is benign: a stale read can only make detection more conservative.
        self._last_activity = self.clock()
        self.stalls = 0
        # Suppression window for the gate: send nothing while `clock() < suppress_until`, but keep
        # the process alive and the ledger open. That produces a HOLE IN THE LEDGER, which must read
        # as `client-send-stall` downstream -- distinct from a killed sender, which leaves the ledger
        # unclosed and must read as `insufficient-attribution`.
        self.suppress_until: float | None = None
        # Optional start. Without it a suppression beginning at t=0 leaves no *interior* hole, so a
        # timeline comparison cannot see it -- the gap has to sit between two stretches of sending.
        self.suppress_from: float | None = None

    # -- setup -----------------------------------------------------------------
    def bind(self, families: Iterable[str]) -> None:
        """Open exactly the sockets the cell asked for. Nothing else is allowed to exist."""
        for family in families:
            if family not in FAMILY_AF:
                raise ValueError(f"unknown family {family!r}")
            if family in self.channels:
                continue
            self.channels[family] = FamilyChannel.open(family, self.host, self.port)
            self.ledger.write(
                {
                    "t": "channel",
                    "family": family,
                    "local": describe_local_address(family, self.host),
                }
            )

    def bound_families(self) -> tuple[str, ...]:
        return tuple(sorted(self.channels))

    def _require(self, family: str) -> FamilyChannel:
        channel = self.channels.get(family)
        if channel is None:
            # The whole point of strict binding: a family that was not requested cannot be used,
            # even if the host could reach it. Silent fallback would erase the control variable.
            raise RuntimeError(
                f"refusing to send on {family}: this cell bound only {self.bound_families()}"
            )
        return channel

    # -- sending ---------------------------------------------------------------
    def _next_seq(self, stream_id: int, family: str) -> int:
        key = (stream_id, family)
        seq = self.seq.get(key, 0) + 1
        self.seq[key] = seq
        return seq

    def send_one(self, stream: StreamSpec, family: str, *, now: float | None = None) -> int:
        """Build, send and record one datagram. Returns bytes on the wire."""
        channel = self._require(family)
        seq = self._next_seq(stream.stream_id, family)
        payload = bytes([seq & 0xFF]) * stream.pkt_size
        packet = Packet(
            msg_type=MsgType.DATA if stream.name != "video" else MsgType.BULK,
            session_id=self.session_id,
            seq=seq,
            stream_id=stream.stream_id,
            nonce=0,
            send_ts_ns=self.wall_ns(),
            payload=payload,
        )
        wire = encode(packet, self.key)
        mono = self.mono_ns()
        # Register the expected reply BEFORE sending. The server can echo in tens of microseconds on
        # a fast path, and the reply thread would then find no entry: the reply was counted unknown,
        # the entry leaked, and the downlink looked worse than it was. Measured on loopback: 10 of 608
        # replies were unmatched for exactly this reason.
        channel.note_sent(stream.stream_id, seq, mono, len(wire))
        try:
            channel.sock.send(wire)
        except OSError:
            channel.send_errors += 1
            # Undo the reservation: nothing was sent, so no reply will ever match it.
            channel.take_outstanding(stream.stream_id, seq)
            self.ledger.write(
                {"t": "send_error", "mono_ns": mono, "family": family, "stream_id": stream.stream_id}
            )
            return 0
        self._last_activity = self.clock()
        self.ledger.write(
            {
                "t": "send",
                "mono_ns": mono,
                "wall_ns": packet.send_ts_ns,
                "family": family,
                "stream_id": stream.stream_id,
                "seq": seq,
                "bytes": len(wire),
            }
        )
        return len(wire)

    def run(self, duration_s: float) -> dict[str, Any]:
        """Send every stream on every bound family for `duration_s`, then drain the echoes."""
        if self.session_id is None:  # pragma: no cover - programmer error
            raise RuntimeError("session_id must be set before running")
        start = self.clock()
        deadline = start + float(duration_s)
        self.ledger.write(
            {
                "t": "start",
                "mono_ns": self.mono_ns(),
                "duration_s": float(duration_s),
                "families": list(self.bound_families()),
                "streams": [
                    {
                        "stream_id": s.stream_id,
                        "name": s.name,
                        "rate_hz": s.rate_hz,
                        "pkt_size": s.pkt_size,
                        "echo": s.echo_enabled,
                    }
                    for s in self.streams
                ],
            }
        )

        for stream in self.streams:
            for family in stream.families:
                if family not in self.channels:
                    continue
                thread = threading.Thread(
                    target=self._send_loop,
                    args=(stream, family, deadline),
                    name=f"send-{stream.name}-{family}",
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)
        for family in self.channels:
            if any(s.echo_enabled for s in self.streams if family in s.families):
                thread = threading.Thread(
                    target=self._echo_loop, args=(family,), name=f"echo-{family}", daemon=True
                )
                thread.start()
                self._threads.append(thread)

        for thread in self._threads:
            thread.join(timeout=max(1.0, duration_s - (self.clock() - start)) + 5.0)
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        return self.stats()

    def _send_loop(self, stream: StreamSpec, family: str, deadline: float) -> None:
        interval = 1.0 / stream.rate_hz
        # The watchdog must scale with the cadence. A fixed 250 ms marked EVERY 1 Hz soak send as a
        # stall (11 "stalls" in a 12 s run), which would have filled a night's soak cells with false
        # client-side exclusions. Same class as the clock-cadence bug: a threshold is meaningless
        # without knowing the period it is measured against.
        stall_threshold = max(self.stall_threshold_s, 3.0 * interval)
        next_at = self.clock()
        # A watchdog on *progress*, not on schedule anchoring. Anchoring the check to `next_at`
        # missed a suspend that happened before the first send -- exactly the window in which
        # somebody starts a run and walks away, which is the whole point of these cells.
        last_tick = self._last_activity
        while not self._stop.is_set():
            now = self.clock()
            if now >= deadline:
                return
            suppressed = (
                self.suppress_until is not None
                and now < self.suppress_until
                and (self.suppress_from is None or now >= self.suppress_from)
            )
            if suppressed:
                # Deliberate silence: no send, no ledger record, no stall claim.
                #
                # `next_at` is re-anchored, NOT left behind. Leaving it meant the pacer "caught up"
                # on resume and repaid every skipped slot at once -- a 300-packet burst after a 5 s
                # suppression, which would pollute the measurement the suppression exists to
                # instrument. A pause is a pause; the schedule restarts, it does not back-fill.
                last_tick = now
                next_at = now + interval
                self.sleeper(min(interval, max(0.01, self.suppress_until - now)))
                continue
            gap = now - last_tick
            if gap > stall_threshold:
                # We were not scheduled. That is our failure, recorded as ours.
                self.stalls += 1
                self.ledger.write(
                    {
                        "t": "stall",
                        "mono_ns": self.mono_ns(),
                        "late_ms": round(gap * 1000.0, 3),
                        "where": "send",
                        "family": family,
                        "stream_id": stream.stream_id,
                    }
                )
                next_at = now
            last_tick = now
            self.send_one(stream, family, now=now)
            self._last_activity = now
            next_at += interval
            delay = next_at - self.clock()
            if delay > 0:
                self.sleeper(delay)

    def _echo_loop(self, family: str) -> None:
        channel = self.channels[family]
        while not self._stop.is_set():
            try:
                data = channel.sock.recv(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                # Windows surfaces ICMP port-unreachable this way. It is not downlink loss.
                channel.echo_errors += 1
                continue
            except OSError:
                channel.echo_errors += 1
                continue
            mono = self.mono_ns()
            try:
                packet = decode(data, self.key)
            except ProtocolError:
                channel.echo_bad_mac += 1
                continue
            if not packet.is_echo:
                continue
            sent_at = channel.take_outstanding(packet.stream_id, packet.seq)
            if sent_at is None:
                # A reply we cannot match is evidence, not noise: either the server echoed twice or
                # the client popped the entry already. Counting it and moving on made that
                # indistinguishable from a lost reply, and the ledger could not answer the question
                # afterwards because nothing was written.
                channel.echo_unknown += 1
                self.ledger.write(
                    {
                        "t": "echo_unknown",
                        "mono_ns": mono,
                        "family": family,
                        "stream_id": packet.stream_id,
                        "seq": packet.seq,
                    }
                )
                continue
            channel.echoes += 1
            hold_us = packet.trailer.server_hold_us if packet.trailer else 0
            self.ledger.write(
                {
                    "t": "echo",
                    "mono_ns": mono,
                    "family": family,
                    "stream_id": packet.stream_id,
                    "seq": packet.seq,
                    "rtt_ns": mono - sent_at,
                    "server_hold_us": hold_us,
                    "arrival_index": packet.trailer.arrival_index if packet.trailer else None,
                }
            )

    # -- teardown and reporting ------------------------------------------------
    def close(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        for channel in self.channels.values():
            channel.close()
        self.channels.clear()

    def stats(self) -> dict[str, Any]:
        return {
            "families": {
                family: {
                    "sent": ch.sent,
                    "bytes_sent": ch.bytes_sent,
                    "echoes": ch.echoes,
                    "echo_bad_mac": ch.echo_bad_mac,
                    "echo_unknown": ch.echo_unknown,
                    "echo_errors": ch.echo_errors,
                    "send_errors": ch.send_errors,
                    "outstanding": ch.outstanding(),
                }
                for family, ch in sorted(self.channels.items())
            },
            "stalls": self.stalls,
            "ledger_lines": self.ledger.lines,
        }

    # Set by the caller once the session is issued.
    session_id: int | None = None
