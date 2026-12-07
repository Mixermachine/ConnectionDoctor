"""Packet format: 40-byte header, 24-byte echo trailer, HMAC-SHA256 tag.

Byte offsets are normative (plan §4.1). Two properties this module must never lose:

1. **One valid encoding.** The tag covers ``header[0:32] || payload || trailer?`` and is the last
   thing in the datagram, so there is no ambiguity about where a payload ends.
2. **The echo is the same packet.** ``seq`` and ``send_ts_ns`` are preserved verbatim on the reply;
   the server's own times live in the trailer. That is what makes the four-timestamp chain
   ``client_tx → server_rx → server_tx → client_rx`` joinable per packet.

Sizing: ``40 + payload <= 1200`` (payload <= 1160) and, on echo-enabled streams,
``40 + payload + 24 <= 1200`` (payload <= 1136). Enforced at registration *and* here, because a
single oversize datagram would be silently fragmented by the path under test.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Final

MAGIC: Final[bytes] = b"CDR1"
VERSION: Final[int] = 1

HEADER_LEN: Final[int] = 40
TRAILER_LEN: Final[int] = 24
MAX_DATAGRAM: Final[int] = 1200
MAX_PAYLOAD: Final[int] = MAX_DATAGRAM - HEADER_LEN               # 1160
MAX_PAYLOAD_ECHO: Final[int] = MAX_DATAGRAM - HEADER_LEN - TRAILER_LEN  # 1136
MAC_LEN: Final[int] = 8
MIN_DATAGRAM: Final[int] = HEADER_LEN

# '<' = little-endian, standard sizes, no alignment padding. 4+1+1+2+8+4+2+2+8+8 = 40.
_HEADER = struct.Struct("<4sBBHQIHHQ8s")
# 4+8+8+4 = 24.
_TRAILER = struct.Struct("<IQQI")

assert _HEADER.size == HEADER_LEN
assert _TRAILER.size == TRAILER_LEN


class MsgType(IntEnum):
    DATA = 1
    BULK = 2
    ECHO = 3


class Flag(IntEnum):
    DOWNLINK = 1 << 0          # server → client, i.e. an echo reply
    LAST_OF_BURST = 1 << 1     # last datagram of a synthetic video frame
    PAUSE_BOUNDARY = 1 << 2    # last packet before a deliberate pause / first after it


class ProtocolError(ValueError):
    """Base class. ``reason`` is a stable counter name, not a human sentence."""

    reason = "protocol-error"


class Truncated(ProtocolError):
    reason = "truncated"


class Oversize(ProtocolError):
    reason = "oversize"


class BadMagic(ProtocolError):
    reason = "bad-magic"


class BadVersion(ProtocolError):
    reason = "bad-version"


class BadMsgType(ProtocolError):
    reason = "bad-msg-type"


class MacMismatch(ProtocolError):
    reason = "bad-mac"


class ReplayRejected(ProtocolError):
    reason = "replay"


@dataclass(slots=True)
class EchoTrailer:
    arrival_index: int
    server_rx_rt_ns: int
    server_tx_rt_ns: int
    server_hold_us: int


@dataclass(slots=True)
class Packet:
    msg_type: MsgType
    session_id: int
    seq: int
    stream_id: int
    nonce: int
    send_ts_ns: int
    payload: bytes = b""
    flags: int = 0
    version: int = VERSION
    trailer: EchoTrailer | None = None
    # Filled in by the receiver, never by the wire.
    src: tuple[str, int] | None = field(default=None, compare=False)

    # -- flag helpers ----------------------------------------------------------
    @property
    def is_echo(self) -> bool:
        return self.msg_type == MsgType.ECHO

    @property
    def is_downlink(self) -> bool:
        return bool(self.flags & Flag.DOWNLINK)

    def has_flag(self, flag: Flag) -> bool:
        return bool(self.flags & flag)

    @property
    def wire_len(self) -> int:
        return HEADER_LEN + len(self.payload) + (TRAILER_LEN if self.trailer else 0)


def _mac(key: bytes, head: bytes, payload: bytes, trailer: bytes | None) -> bytes:
    h = hmac.new(key, head, hashlib.sha256)
    h.update(payload)
    if trailer:
        h.update(trailer)
    return h.digest()[:MAC_LEN]


def expected_mac_len_for(msg_type: MsgType) -> int:
    return HEADER_LEN + (TRAILER_LEN if msg_type == MsgType.ECHO else 0)


def validate_sizes(payload_len: int, *, echo: bool) -> None:
    """Registration-time guard: refuse a configuration we would have to fragment."""
    limit = MAX_PAYLOAD_ECHO if echo else MAX_PAYLOAD
    if payload_len < 0:
        raise Oversize("negative payload length")
    if payload_len > limit:
        raise Oversize(
            f"payload {payload_len} B exceeds {limit} B "
            f"({'echo-enabled' if echo else 'plain'}: 40 B header"
            f"{' + 24 B trailer' if echo else ''} within a 1200 B datagram)"
        )


def encode(pkt: Packet, key: bytes) -> bytes:
    """Serialise and sign. Raises ``Oversize`` rather than emitting a fragmentable datagram."""
    if pkt.msg_type not in (MsgType.DATA, MsgType.BULK, MsgType.ECHO):
        raise BadMsgType(f"cannot encode msg_type {pkt.msg_type!r}")
    validate_sizes(len(pkt.payload), echo=pkt.msg_type == MsgType.ECHO)
    if not 0 <= pkt.seq <= 0xFFFFFFFF:
        raise ValueError("seq must be a uint32")
    if not 0 <= pkt.stream_id <= 0xFFFF or not 0 <= pkt.nonce <= 0xFFFF:
        raise ValueError("stream_id and nonce must be uint16")
    if not 0 <= pkt.session_id <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("session_id must be a uint64")
    if not 0 <= pkt.send_ts_ns <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("send_ts_ns must be a uint64")

    trailer_bytes = b""
    if pkt.trailer is not None:
        if pkt.msg_type != MsgType.ECHO:
            raise ValueError("a trailer is only valid on an echo reply")
        trailer_bytes = _TRAILER.pack(
            pkt.trailer.arrival_index & 0xFFFFFFFF,
            pkt.trailer.server_rx_rt_ns & 0xFFFFFFFFFFFFFFFF,
            pkt.trailer.server_tx_rt_ns & 0xFFFFFFFFFFFFFFFF,
            min(pkt.trailer.server_hold_us, 0xFFFFFFFF),
        )
    elif pkt.msg_type == MsgType.ECHO:
        raise ValueError("an echo reply requires a trailer")

    head_wo_mac = _HEADER.pack(
        MAGIC,
        pkt.version,
        int(pkt.msg_type),
        pkt.flags & 0xFFFF,
        pkt.session_id,
        pkt.seq,
        pkt.stream_id,
        pkt.nonce,
        pkt.send_ts_ns,
        b"\x00" * MAC_LEN,
    )[:32]
    mac = _mac(key, head_wo_mac, pkt.payload, trailer_bytes or None)
    return head_wo_mac + mac + pkt.payload + trailer_bytes


def decode(
    data: bytes,
    key: bytes,
    *,
    verify_mac: bool = True,
) -> Packet:
    """Parse and (by default) authenticate a datagram.

    Ordering is deliberate: length → magic → version → type → MAC → trailer. A junk datagram is
    rejected with a cheap comparison before any HMAC work, and *nothing* is allocated per session
    until the MAC verifies (plan §8.5).
    """
    n = len(data)
    if n < MIN_DATAGRAM:
        raise Truncated(f"{n} B is below the {MIN_DATAGRAM} B header")
    if n > MAX_DATAGRAM:
        raise Oversize(f"{n} B exceeds the {MAX_DATAGRAM} B datagram budget")

    magic, version, msg_type_raw, flags, session_id, seq, stream_id, nonce, send_ts_ns, mac = (
        _HEADER.unpack_from(data, 0)
    )
    if magic != MAGIC:
        raise BadMagic(f"magic {magic!r} is not {MAGIC!r}")
    if version != VERSION:
        raise BadVersion(f"version {version} is not {VERSION}")
    try:
        msg_type = MsgType(msg_type_raw)
    except ValueError:
        raise BadMsgType(f"unknown msg_type {msg_type_raw}") from None

    body_end = n - (TRAILER_LEN if msg_type is MsgType.ECHO else 0)
    if body_end < HEADER_LEN:
        raise Truncated(f"echo reply of {n} B cannot hold a {TRAILER_LEN} B trailer")
    payload = memoryview(data)[HEADER_LEN:body_end].tobytes()
    trailer_bytes = data[body_end:] if msg_type is MsgType.ECHO else b""

    if verify_mac:
        expected = _mac(key, data[:32], payload, trailer_bytes or None)
        if not hmac.compare_digest(expected, mac):
            raise MacMismatch("tag does not verify")

    trailer = None
    if msg_type is MsgType.ECHO:
        arrival_index, srv_rx, srv_tx, hold_us = _TRAILER.unpack(trailer_bytes)
        trailer = EchoTrailer(
            arrival_index=arrival_index,
            server_rx_rt_ns=srv_rx,
            server_tx_rt_ns=srv_tx,
            server_hold_us=hold_us,
        )

    return Packet(
        msg_type=msg_type,
        session_id=session_id,
        seq=seq,
        stream_id=stream_id,
        nonce=nonce,
        send_ts_ns=send_ts_ns,
        payload=payload,
        flags=flags,
        version=version,
        trailer=trailer,
    )


def make_echo(request: Packet, *, arrival_index: int, rx_rt_ns: int, tx_rt_ns: int) -> Packet:
    """Build the reply: same ``seq``/``send_ts_ns``/payload, server times in the trailer.

    Amplification is bounded by construction: the only added bytes are the 24-byte trailer.
    """
    hold_ns = max(0, tx_rt_ns - rx_rt_ns)
    return Packet(
        msg_type=MsgType.ECHO,
        session_id=request.session_id,
        seq=request.seq,
        stream_id=request.stream_id,
        nonce=request.nonce,
        send_ts_ns=request.send_ts_ns,
        payload=request.payload,
        flags=(request.flags | Flag.DOWNLINK) & 0xFFFF,
        trailer=EchoTrailer(
            arrival_index=arrival_index,
            server_rx_rt_ns=rx_rt_ns,
            server_tx_rt_ns=tx_rt_ns,
            server_hold_us=min(hold_ns // 1000, 0xFFFFFFFF),
        ),
    )


def random_seq() -> int:
    return secrets.randbits(32)


def random_session_id() -> int:
    # 63 bits, not 64: SQLite's INTEGER is signed, and a negative session id in a URL is a trap
    # that costs nothing to avoid. A zero id is never issued (it reads as "unset" in logs).
    return secrets.randbits(63) or 1


@dataclass(frozen=True, slots=True)
class HeaderPeek:
    """Just enough identity to look up a session before doing any HMAC or payload work."""

    msg_type: MsgType
    session_id: int
    stream_id: int
    seq: int
    flags: int
    wire_len: int


def peek(data: bytes) -> HeaderPeek:
    """Validate the cheap invariants and return the header fields, without copying the payload.

    Plan §8.5: malformed packets are counted and dropped before any per-session allocation. This
    is the function that guarantees that ordering — nothing is allocated by session until after
    this returns and the MAC verifies.
    """
    n = len(data)
    if n < MIN_DATAGRAM:
        raise Truncated(f"{n} B is below the {MIN_DATAGRAM} B header")
    if n > MAX_DATAGRAM:
        raise Oversize(f"{n} B exceeds the {MAX_DATAGRAM} B datagram budget")
    magic, version, msg_type_raw = data[0:4], data[4], data[5]
    if magic != MAGIC:
        raise BadMagic(f"magic {magic!r} is not {MAGIC!r}")
    if version != VERSION:
        raise BadVersion(f"version {version} is not {VERSION}")
    try:
        msg_type = MsgType(msg_type_raw)
    except ValueError:
        raise BadMsgType(f"unknown msg_type {msg_type_raw}") from None
    if msg_type is MsgType.ECHO and n < HEADER_LEN + TRAILER_LEN:
        raise Truncated("too short for an echo trailer")
    flags, session_id, seq, stream_id = struct.unpack_from("<HQIH", data, 6)
    return HeaderPeek(
        msg_type=msg_type,
        session_id=session_id,
        stream_id=stream_id,
        seq=seq,
        flags=flags,
        wire_len=n,
    )


# --------------------------------------------------------------------------------------
# Replay window
# --------------------------------------------------------------------------------------

class ReplayVerdict(IntEnum):
    NEW = 0
    DUPLICATE = 1
    TOO_OLD = 2


class _StreamWindow:
    """Highest-seen tracking for one ``(stream_id, direction, family)`` sequence space."""

    __slots__ = ("highest", "seen")

    def __init__(self) -> None:
        self.highest = -1
        self.seen: set[int] = set()

    def check(self, seq: int, window: int) -> ReplayVerdict:
        if self.highest < 0:
            self.highest = seq
            self.seen.add(seq)
            return ReplayVerdict.NEW

        ahead = (seq - self.highest) & 0xFFFFFFFF
        if ahead == 0:
            return ReplayVerdict.DUPLICATE
        if ahead < 0x80000000:
            # New highest; prune entries that fell out of the window once the set grows.
            self.highest = seq
            self.seen.add(seq)
            if len(self.seen) > window * 4:
                self.seen = {s for s in self.seen if ((seq - s) & 0xFFFFFFFF) <= window}
            return ReplayVerdict.NEW

        age = (-ahead) & 0xFFFFFFFF
        if age > window:
            return ReplayVerdict.TOO_OLD
        if seq in self.seen:
            return ReplayVerdict.DUPLICATE
        # In-window, unseen, older than the highest: a reordered packet, not a replay.
        # It is legitimate (the whole point of R1 is to measure reordering), so accept it.
        return ReplayVerdict.NEW


class ReplayWindow:
    """Per-session replay/reorder guard, keyed by ``stream_id`` and a caller-supplied lane.

    The lane exists because ``seq`` is per ``(stream_id, direction, family)``. Mixing v4 and v6
    into one window would make every interleaved packet look ancient.
    """

    def __init__(self, window: int = 4096) -> None:
        self.window = window
        self._streams: dict[tuple[int, str], _StreamWindow] = {}
        self.duplicates = 0
        self.too_old = 0

    def check(self, stream_id: int, seq: int, lane: str = "up") -> ReplayVerdict:
        key = (stream_id, lane)
        window = self._streams.get(key)
        if window is None:
            window = self._streams[key] = _StreamWindow()
        verdict = window.check(seq, self.window)
        if verdict is ReplayVerdict.DUPLICATE:
            self.duplicates += 1
        elif verdict is ReplayVerdict.TOO_OLD:
            self.too_old += 1
        return verdict

    def reset(self) -> None:
        self._streams.clear()
        self.duplicates = 0
        self.too_old = 0
