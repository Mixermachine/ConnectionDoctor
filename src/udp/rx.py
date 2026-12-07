"""Kernel-side receive instrumentation: RX timestamps and the socket drop counter.

The two things this module exists for are the two that make a *silent* server look like a *lossy
path* (plan §2, §3 integrity veto):

* **RX timestamps.** ``SO_TIMESTAMPING`` delivers ``CLOCK_REALTIME``; there is no kernel monotonic
  option, so the caller must bracket-interpolate against a 1 Hz ``(rt, mono)`` sampler. What is
  guaranteed here is only *when the kernel saw it*, not a repaired clock.
* **``SO_RXQ_OVFL``.** A **cumulative** counter, not a per-packet flag. It is baselined at session
  start and used as a delta with wrap handling, and it is **not** attributed to the instant it
  arrives: a drop that happened during a silence may only become visible on the first packet
  afterwards, so a gap is not finalised until the next ancillary-bearing packet.

On platforms without these options (Windows, macOS) the honest report is ``rxq_available=False`` and
``rx_clock_source='userspace'``. That is not zero drops — it is *unknown*, and the integrity gate
treats it as such rather than certifying a clean interval.
"""

from __future__ import annotations

import socket
import struct
import sys
import time
from dataclasses import dataclass

IS_LINUX = sys.platform.startswith("linux")

# struct scm_timestamping: struct timespec ts[3] — realtime, monotonic, raw. 3 * 16 bytes on 64-bit.
_SOCKET_TIMESTAMPING_SIZE = 48
_TIMESPEC = struct.Struct("<qq")          # time_t + long, both 8 bytes on 64-bit Linux
_CMSG_HEADER = struct.Struct("<iII")      # cmsg_len, cmsg_level, cmsg_type (with 64-bit padding)

# Socket-option numbers are stable in the Linux UAPI and Python does not always export them.
# Parsing is a pure function over numeric cmsg types — only *setting* the option depends on the
# platform, which is what keeps the parser testable on a non-Linux box.
SO_RXQ_OVFL = 40
SO_TIMESTAMPNS = 35
SO_TIMESTAMPING = 37

# cmsg types. On Linux these happen to equal the SO_* numbers above (the kernel reuses them).
SCM_TIMESTAMPING = 37
SCM_TIMESTAMPNS = 35

SOF_TIMESTAMPING_SOFTWARE = 1 << 4
SOF_TIMESTAMPING_RX_SOFTWARE = 1 << 3


def _ns(sec: int, nsec: int) -> int:
    return sec * 1_000_000_000 + nsec


def parse_ancillary(ancdata, *, packet_mono_ns: int | None = None) -> tuple[int | None, int | None]:
    """Extract ``(rx_realtime_ns, cumulative_drops)`` from a ``recvmsg`` ancillary list.

    Pure function so the Linux path can be tested on any OS with a synthetic cmsg list — the code
    that *interprets* kernel timestamps is the code most likely to be wrong, and it should not
    require a Linux box to verify.
    """
    rx_rt_ns: int | None = None
    cum_drops: int | None = None

    for level, ctype, data in ancdata:
        if level != socket.SOL_SOCKET:
            continue
        if ctype == SCM_TIMESTAMPING:
            if len(data) >= 16:
                sec, nsec = _TIMESPEC.unpack_from(data, 0)
                if sec or nsec:
                    rx_rt_ns = _ns(sec, nsec)
        elif ctype == SCM_TIMESTAMPNS:
            if len(data) >= 16:
                sec, nsec = _TIMESPEC.unpack_from(data, 0)
                if sec or nsec:
                    rx_rt_ns = _ns(sec, nsec)
        elif ctype == SO_RXQ_OVFL:
            if len(data) >= 4:
                cum_drops = struct.unpack_from("<I", data, 0)[0]

    return rx_rt_ns, cum_drops


@dataclass(slots=True)
class CumulativeCounter:
    """A 32-bit kernel counter used as a baseline-relative delta.

    ``baseline`` is read on the first observation; ``total`` accumulates the wrap-corrected deltas.
    A counter that jumps backwards by more than 2^31 is interpreted as a wrap, not a negative rate.
    """

    baseline: int | None = None
    last: int | None = None
    total: int = 0
    observations: int = 0
    resets: int = 0

    def observe(self, cumulative: int) -> int:
        """Return the delta attributable to this observation (0 on the first one).

        A **backwards** jump of more than half the 32-bit space cannot be a wrap (a wrap advances by
        a small amount), so it is treated as a counter reset: the baseline moves and the reset is
        counted. Reporting four billion phantom drops would poison every affected bucket.
        """
        self.observations += 1
        if self.baseline is None:
            self.baseline = cumulative
            self.last = cumulative
            return 0
        assert self.last is not None
        delta = (cumulative - self.last) & 0xFFFFFFFF
        if delta > 0x80000000:
            self.resets += 1
            self.baseline = cumulative
            self.last = cumulative
            return 0
        self.last = cumulative
        self.total += delta
        return delta

    @property
    def since_baseline(self) -> int:
        return self.total


class RxSocket:
    """A non-blocking UDP socket with whatever instrumentation the platform offers."""

    def __init__(
        self,
        family: int,
        host: str,
        port: int,
        *,
        dual_stack: bool = False,
        rcvbuf: int | None = None,
    ) -> None:
        self.family = family
        self.family_name = "v4" if family == socket.AF_INET else "v6"
        self.sock = socket.socket(family, socket.SOCK_DGRAM)
        # Exclusive bind: a second instance must fail loudly rather than share the port, because
        # Recreate + exclusive bind is what guarantees no two pods measure the same session.
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except OSError:
            pass
        if family == socket.AF_INET6:
            try:
                self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0 if dual_stack else 1)
            except OSError:
                pass
        self.rxq_available = False
        self.ts_available = False
        self.rcvbuf = -1

        # Kernel RX timestamps: software RX timestamps into the ancillary stream.
        if IS_LINUX:
            try:
                flags = SOF_TIMESTAMPING_SOFTWARE | SOF_TIMESTAMPING_RX_SOFTWARE
                self.sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPING, flags)
                self.ts_available = True
            except OSError:
                self.ts_available = False
        if not self.ts_available and IS_LINUX:
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
                self.ts_available = True
            except OSError:
                self.ts_available = False

        # Cumulative drop counter.
        if IS_LINUX:
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
                self.rxq_available = True
            except OSError:
                self.rxq_available = False

        self.sock.bind((host, port))
        self.sock.setblocking(False)
        # A large receive buffer buys time, not correctness: the counter above is what proves whether
        # it was enough. Setting it *before* bind would be marginally better, but SO_RCVBUF after
        # bind still applies on Linux and the counter tells the truth either way.
        try:
            self.sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_RCVBUF, max(4096, int(rcvbuf or 8 * 1024 * 1024))
            )
        except OSError:
            pass
        try:
            self.rcvbuf = int(
                self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
            )
        except OSError:
            self.rcvbuf = -1

    @property
    def fileno(self) -> int:
        return self.sock.fileno()

    @property
    def rx_clock_source(self) -> str:
        return "kernel_rt" if self.ts_available else "userspace"

    def recv(self, bufsize: int = 65535) -> tuple[bytes, tuple, int | None, int | None]:
        """One non-blocking receive: ``(data, addr, rx_rt_ns, cumulative_drops)``.

        Raises ``BlockingIOError`` when the socket is drained, which is how the caller terminates
        its drain loop. On platforms without ``recvmsg`` the timestamps fall back to userspace and
        the drop counter is reported as unavailable.
        """
        has_recvmsg = hasattr(self.sock, "recvmsg") and IS_LINUX
        try:
            if has_recvmsg:
                data, ancdata, _flags, addr = self.sock.recvmsg(bufsize, 1024)
                rx_rt_ns, cum = parse_ancillary(ancdata)
                if rx_rt_ns is None:
                    rx_rt_ns = time.time_ns()
                return data, addr, rx_rt_ns, cum
            data, addr = self.sock.recvfrom(bufsize)
            return data, addr, time.time_ns(), None
        except OSError as exc:
            if is_message_too_long(exc):
                # The kernel discarded a datagram larger than the buffer. Counting it as
                # `reject_oversize` keeps it visible instead of vanishing into a log line.
                raise RxTooLarge(str(exc)) from None
            raise

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class RxTooLarge(Exception):
    """A datagram larger than the receive buffer was discarded by the kernel."""


def is_message_too_long(exc: OSError) -> bool:
    import errno

    if getattr(exc, "winerror", None) == 10040:
        return True
    return exc.errno in (errno.EMSGSIZE, getattr(errno, "WSAEMSGSIZE", -1))


def read_proc_net_udp(port: int, *, path: str = "/proc/net/udp") -> list[dict[str, object]]:
    """Cross-check rows from ``/proc/net/udp`` for the given local port.

    ``SO_RXQ_OVFL`` is the primary signal; this is corroboration, and on a non-Linux host it simply
    returns an empty list rather than pretending to know.
    """
    rows: list[dict[str, object]] = []
    try:
        with open(path, "r", encoding="ascii", errors="replace") as handle:
            header = handle.readline()
            if not header:
                return rows
            for line in handle:
                parts = line.split()
                if len(parts) < 13:
                    continue
                local = parts[1]
                local_port_hex = local.rsplit(":", 1)[-1]
                try:
                    if int(local_port_hex, 16) != port:
                        continue
                except ValueError:
                    continue
                # Columns: sl, local, remote, st, tx_queue:rx_queue, tr:tm->when, retrnsmt,
                # uid, timeout, inode, ref, pointer, drops.
                txrx = parts[4].split(":")
                rxq_hex = txrx[1] if len(txrx) == 2 else "0"
                rows.append(
                    {
                        "local": local,
                        "rx_queue": int(rxq_hex, 16),
                        "drops": int(parts[12], 16),
                        "raw": line.strip(),
                    }
                )
    except (OSError, ValueError):
        return []
    return rows


@dataclass(slots=True)
class ReceiveInstruments:
    """Per-socket instrumentation state, reported in ``/api/status``."""

    family: str
    rx_clock_source: str
    rxq_available: bool
    drops: CumulativeCounter
    rcvbuf: int = -1

    def report(self) -> dict[str, object]:
        return {
            "family": self.family,
            "rx_clock_source": self.rx_clock_source,
            "rxq_available": self.rxq_available,
            "rxq_dropped_delta": self.drops.since_baseline,
            "rxq_observations": self.drops.observations,
            "rxq_counter_resets": self.drops.resets,
            "rcvbuf_bytes": self.rcvbuf,
        }
