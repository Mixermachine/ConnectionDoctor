"""Phase 1 gate: the wire format is exactly as specified, and every malformed input is refused.

The offsets are normative (plan §4.1), so the tests pin bytes, not just round-trips: a round-trip
test passes for any self-consistent layout, including a wrong one.
"""

from __future__ import annotations

import struct

import pytest

from src.udp.protocol import (
    HEADER_LEN,
    MAC_LEN,
    MAGIC,
    MAX_DATAGRAM,
    MAX_PAYLOAD,
    MAX_PAYLOAD_ECHO,
    TRAILER_LEN,
    VERSION,
    BadMagic,
    BadMsgType,
    BadVersion,
    EchoTrailer,
    Flag,
    MacMismatch,
    MsgType,
    Oversize,
    Packet,
    ReplayVerdict,
    ReplayWindow,
    Truncated,
    decode,
    encode,
    make_echo,
    validate_sizes,
)

KEY = bytes(range(32))


def pkt(**kw) -> Packet:
    base = dict(
        msg_type=MsgType.DATA,
        session_id=0x1122334455667788,
        seq=0x2A,
        stream_id=1,
        nonce=0x00FF,
        send_ts_ns=1_700_000_000_000_000_000,
        payload=b"x" * 160,
    )
    base.update(kw)
    return Packet(**base)


# -- layout ---------------------------------------------------------------------------

def test_header_is_exactly_40_bytes() -> None:
    assert HEADER_LEN == 40
    assert TRAILER_LEN == 24
    assert len(encode(pkt(payload=b""), KEY)) == 40
    assert len(encode(pkt(), KEY)) == 40 + 160


def test_byte_offsets_are_normative() -> None:
    wire = encode(pkt(), KEY)
    assert wire[0:4] == b"CDR1"
    assert wire[4] == VERSION
    assert wire[5] == int(MsgType.DATA)
    assert struct.unpack_from("<H", wire, 6)[0] == 0            # flags
    assert struct.unpack_from("<Q", wire, 8)[0] == 0x1122334455667788
    assert struct.unpack_from("<I", wire, 16)[0] == 0x2A
    assert struct.unpack_from("<H", wire, 20)[0] == 1
    assert struct.unpack_from("<H", wire, 22)[0] == 0x00FF
    assert struct.unpack_from("<Q", wire, 24)[0] == 1_700_000_000_000_000_000
    assert len(wire[32:40]) == MAC_LEN
    assert wire[40:] == b"x" * 160


def test_round_trip_preserves_every_field() -> None:
    original = pkt(flags=int(Flag.LAST_OF_BURST), msg_type=MsgType.BULK)
    back = decode(encode(original, KEY), KEY)
    for field in ("msg_type", "session_id", "seq", "stream_id", "nonce", "send_ts_ns",
                  "payload", "flags"):
        assert getattr(back, field) == getattr(original, field), field


def test_echo_trailer_layout_and_round_trip() -> None:
    request = pkt()
    reply = make_echo(request, arrival_index=7, rx_rt_ns=100, tx_rt_ns=250_100)
    wire = encode(reply, KEY)
    assert len(wire) == 40 + 160 + 24
    body_end = len(wire) - TRAILER_LEN
    idx, srv_rx, srv_tx, hold_us = struct.unpack("<IQQI", wire[body_end:])
    assert (idx, srv_rx, srv_tx, hold_us) == (7, 100, 250_100, 250)

    back = decode(wire, KEY)
    assert back.trailer == EchoTrailer(
        arrival_index=7, server_rx_rt_ns=100, server_tx_rt_ns=250_100, server_hold_us=250
    )


def test_echo_preserves_seq_and_send_ts_verbatim() -> None:
    """The four-timestamp chain only joins if these two survive the round trip unchanged."""
    request = pkt(seq=99, send_ts_ns=123456789)
    reply = decode(encode(make_echo(request, arrival_index=0, rx_rt_ns=1, tx_rt_ns=2), KEY), KEY)
    assert reply.seq == 99
    assert reply.send_ts_ns == 123456789
    assert reply.payload == request.payload
    assert reply.is_downlink


def test_echo_growth_is_bounded_by_the_trailer() -> None:
    request = pkt()
    reply = make_echo(request, arrival_index=1, rx_rt_ns=0, tx_rt_ns=0)
    assert reply.wire_len - request.wire_len == TRAILER_LEN


def test_server_hold_is_clamped_not_wrapped() -> None:
    reply = make_echo(pkt(), arrival_index=0, rx_rt_ns=0, tx_rt_ns=10**18)
    assert reply.trailer is not None
    assert reply.trailer.server_hold_us == 0xFFFFFFFF


# -- sizing ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload_len,echo", [(MAX_PAYLOAD, False), (MAX_PAYLOAD_ECHO, True)])
def test_size_limits_are_exact(payload_len: int, echo: bool) -> None:
    validate_sizes(payload_len, echo=echo)
    assert HEADER_LEN + payload_len + (TRAILER_LEN if echo else 0) <= MAX_DATAGRAM


@pytest.mark.parametrize("payload_len,echo", [(MAX_PAYLOAD + 1, False), (MAX_PAYLOAD_ECHO + 1, True)])
def test_one_byte_over_the_limit_is_refused(payload_len: int, echo: bool) -> None:
    with pytest.raises(Oversize):
        validate_sizes(payload_len, echo=echo)


def test_encode_refuses_to_emit_an_oversize_datagram() -> None:
    with pytest.raises(Oversize):
        encode(pkt(payload=b"x" * (MAX_PAYLOAD + 1)), KEY)


# -- rejects --------------------------------------------------------------------------

def test_truncated_header_is_rejected() -> None:
    with pytest.raises(Truncated):
        decode(b"CDR1" + b"\x00" * 10, KEY)


def test_oversize_datagram_is_rejected() -> None:
    with pytest.raises(Oversize):
        decode(b"\x00" * (MAX_DATAGRAM + 1), KEY)


def test_bad_magic_is_rejected_before_any_hmac_work() -> None:
    wire = bytearray(encode(pkt(), KEY))
    wire[0:4] = b"EVIL"
    with pytest.raises(BadMagic):
        decode(bytes(wire), KEY)


def test_bad_version_is_rejected() -> None:
    wire = bytearray(encode(pkt(), KEY))
    wire[4] = 2
    with pytest.raises(BadVersion):
        decode(bytes(wire), KEY)


def test_unknown_msg_type_is_rejected() -> None:
    wire = bytearray(encode(pkt(), KEY))
    wire[5] = 9
    with pytest.raises(BadMsgType):
        decode(bytes(wire), KEY)


def test_wrong_key_fails_the_mac() -> None:
    with pytest.raises(MacMismatch):
        decode(encode(pkt(), KEY), b"\x01" * 32)


def test_timestamp_tamper_fails_the_mac() -> None:
    """The whole header including send_ts_ns is authenticated (plan §4.1)."""
    wire = bytearray(encode(pkt(), KEY))
    struct.pack_into("<Q", wire, 24, 1)
    with pytest.raises(MacMismatch):
        decode(bytes(wire), KEY)


def test_seq_tamper_fails_the_mac() -> None:
    wire = bytearray(encode(pkt(), KEY))
    struct.pack_into("<I", wire, 16, 0xDEAD)
    with pytest.raises(MacMismatch):
        decode(bytes(wire), KEY)


def test_payload_tamper_fails_the_mac() -> None:
    wire = bytearray(encode(pkt(), KEY))
    wire[HEADER_LEN] ^= 0xFF
    with pytest.raises(MacMismatch):
        decode(bytes(wire), KEY)


def test_trailer_tamper_fails_the_mac() -> None:
    """A forged arrival_index would corrupt the downlink split, so it is authenticated too."""
    wire = bytearray(encode(make_echo(pkt(), arrival_index=1, rx_rt_ns=5, tx_rt_ns=6), KEY))
    wire[-1] ^= 0xFF
    with pytest.raises(MacMismatch):
        decode(bytes(wire), KEY)


def test_echo_header_with_no_room_for_a_trailer_is_truncated() -> None:
    """A 40 B datagram claiming to be an echo cannot hold the 24 B trailer."""
    bad = bytearray(encode(pkt(payload=b""), KEY))
    bad[5] = int(MsgType.ECHO)
    with pytest.raises(Truncated):
        decode(bytes(bad), KEY, verify_mac=False)


def test_echo_claim_on_a_plain_packet_fails_the_mac() -> None:
    """Relabelling a data packet as an echo moves 24 payload bytes into the trailer; the
    trailer is authenticated, so the forgery cannot verify."""
    bad = bytearray(encode(pkt(), KEY))
    bad[5] = int(MsgType.ECHO)
    with pytest.raises(MacMismatch):
        decode(bytes(bad), KEY)


def test_encode_requires_a_trailer_on_echo() -> None:
    with pytest.raises(ValueError, match="trailer"):
        encode(pkt(msg_type=MsgType.ECHO), KEY)


# -- replay window --------------------------------------------------------------------

def test_first_packet_is_new_and_repeat_is_duplicate() -> None:
    w = ReplayWindow(window=4096)
    assert w.check(1, 100) is ReplayVerdict.NEW
    assert w.check(1, 100) is ReplayVerdict.DUPLICATE
    assert w.duplicates == 1


def test_packet_older_than_the_window_is_rejected() -> None:
    w = ReplayWindow(window=64)
    w.check(1, 10_000)
    assert w.check(1, 10_000 - 65) is ReplayVerdict.TOO_OLD
    assert w.check(1, 10_000 - 64) is ReplayVerdict.NEW  # boundary is inclusive


def test_reordering_inside_the_window_is_accepted() -> None:
    """R1 exists to measure reordering; the window must not classify a late packet as a replay."""
    w = ReplayWindow(window=4096)
    for seq in (10, 11, 13):
        w.check(1, seq)
    assert w.check(1, 12) is ReplayVerdict.NEW
    assert w.duplicates == 0


def test_seq_wraparound_is_handled() -> None:
    w = ReplayWindow(window=16)
    assert w.check(1, 0xFFFFFFFF) is ReplayVerdict.NEW
    assert w.check(1, 0) is ReplayVerdict.NEW
    assert w.check(1, 1) is ReplayVerdict.NEW
    assert w.check(1, 0xFFFFFFFE) is ReplayVerdict.NEW  # reordered across the wrap, still in window
    assert w.check(1, 0xFFFFFFFF) is ReplayVerdict.DUPLICATE  # and a genuine repeat is still caught


def test_lanes_do_not_share_a_window() -> None:
    """seq is per (stream_id, direction, family); v4 and v6 must not poison each other."""
    w = ReplayWindow(window=16)
    w.check(1, 5_000, lane="up:v4")
    assert w.check(1, 10, lane="up:v6") is ReplayVerdict.NEW
    assert w.check(2, 10, lane="up:v4") is ReplayVerdict.NEW


def test_window_set_stays_bounded() -> None:
    w = ReplayWindow(window=8)
    for seq in range(5_000):
        w.check(1, seq)
    internal = w._streams[(1, "up")]
    assert len(internal.seen) <= 8 * 4 + 1
