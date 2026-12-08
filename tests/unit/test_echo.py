"""Gate 1: the downlink must be able to prove its own drops.

The echo path is where a diagnostic tool is most tempted to lie, because a missing reply looks
exactly like a missing request. These tests pin five separate things:

1. A reply is *the same packet*: ``seq`` and ``send_ts_ns`` verbatim, payload identical, exactly
   +24 B, ``msg_type=ECHO``, ``DOWNLINK`` set, MAC valid over the longer buffer.
2. It leaves from the socket the request arrived on (the only tuple a NAT will let back through).
3. Three failures are counted separately: could-not-keep-up (``echo_tx_dropped``), chose-not-to
   (``echo_suppressed``), and too-big-to-reply (``echo_oversize``).
4. A stopped session gets no replies, and its queue is counted rather than silently discarded.
5. **A stalled echo queue cannot change the ingest accounting.** This is the promise in
   ``receiver.py``: ``accepted`` means "we have it", not "we tried".
"""

from __future__ import annotations

import pytest

from src.udp.echo import EchoSender
from src.udp.protocol import (
    MAX_DATAGRAM,
    MsgType,
    Packet,
    decode,
    encode,
    peek,
)
from src.state import InstrumentState

KEY = b"test-key-not-secret" * 2


def make_packet(seq: int = 1, payload: bytes = b"x" * 160, flags: int = 0) -> Packet:
    return Packet(
        msg_type=MsgType.DATA,
        session_id=0xDEADBEEFCAFEF00D,
        seq=seq,
        stream_id=1,
        nonce=7,
        send_ts_ns=1_700_000_000_000_000_123,
        payload=payload,
        flags=flags,
    )


class FakeSock:
    """Records what would have been sent. No real socket, so the test cannot be flaky."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple]] = []
        self.fail_next: OSError | None = None

    def sendto(self, data: bytes, addr: tuple) -> int:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        self.sent.append((data, addr))
        return len(data)


@pytest.fixture()
def state() -> InstrumentState:
    return InstrumentState()


# ---------------------------------------------------------------------------------------
# 1. Fidelity
# ---------------------------------------------------------------------------------------

def test_reply_is_the_same_packet_plus_a_trailer(state) -> None:
    sock = FakeSock()
    echo = EchoSender(state=state)
    echo.attach("v4", sock)

    request = make_packet(seq=42)
    echo.offer(family="v4", addr=("192.0.2.5", 51000), pkt=request, key=KEY, rx_rt_ns=1_700_000_000_000_001_000)
    assert echo.drain() == 1

    wire, addr = sock.sent[0]
    assert addr == ("192.0.2.5", 51000)
    assert len(wire) == request.wire_len + 24
    assert wire[5] == int(MsgType.ECHO)

    reply = decode(wire, KEY)  # MAC must verify over header + payload + trailer
    assert reply.is_echo
    assert reply.is_downlink
    # The client computes RTT against its own clock, so these two must be byte-identical.
    assert reply.seq == request.seq
    assert reply.send_ts_ns == request.send_ts_ns
    assert reply.payload == request.payload
    assert reply.trailer is not None
    assert reply.trailer.server_rx_rt_ns == 1_700_000_000_000_001_000
    assert reply.trailer.server_tx_rt_ns > 0


def test_a_repayload_cannot_exceed_the_echo_ceiling(state) -> None:
    """1160 B payloads are legal on a plain stream and impossible to echo inside 1200 B.

    The answer must be a refused echo, not a fragmented one.
    """
    sock = FakeSock()
    echo = EchoSender(state=state)
    echo.attach("v4", sock)
    big = make_packet(payload=b"y" * 1160)
    assert len(encode(big, KEY)) == MAX_DATAGRAM

    echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=big, key=KEY, rx_rt_ns=1)
    assert echo.drain() == 0
    assert sock.sent == []
    assert echo.stats["echo_oversize"] == 1
    assert echo.stats["echo_suppressed"] == 1


def test_a_reply_to_an_unknown_family_is_counted_not_crashed(state) -> None:
    echo = EchoSender(state=state)
    echo.attach("v4", FakeSock())
    echo.offer(family="v6", addr=("2001:db8::1", 1, 0, 0), pkt=make_packet(), key=KEY, rx_rt_ns=1)
    assert echo.drain() == 0
    assert echo.stats["echo_errors"] == 1


def test_a_vanished_client_is_counted_not_raised(state) -> None:
    sock = FakeSock()
    sock.fail_next = OSError("network unreachable")
    echo = EchoSender(state=state)
    echo.attach("v4", sock)
    echo.offer(family="v4", addr=("192.0.2.9", 1), pkt=make_packet(), key=KEY, rx_rt_ns=1)
    assert echo.drain() == 0
    assert echo.stats["echo_errors"] == 1
    # The send failed, so the queue is empty and nothing was silently retried.
    assert echo.depth == 0


# ---------------------------------------------------------------------------------------
# 2. Same socket, and only up to the ceiling
# ---------------------------------------------------------------------------------------

def test_drain_is_rate_limited_and_leaves_the_rest_queued(state) -> None:
    sock = FakeSock()
    echo = EchoSender(state=state, max_hz=10.0, queue_max=1000)
    echo.attach("v4", sock)
    for i in range(300):
        echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(seq=i), key=KEY, rx_rt_ns=1)

    sent = echo.drain(budget=1000)
    assert sent <= 10, "burst must not exceed the bucket"
    assert echo.stats["echo_tx_dropped"] == 0
    assert echo.depth == 300 - sent, "rate limiting must queue, not drop"


def test_a_full_queue_drops_and_counts(state) -> None:
    echo = EchoSender(state=state, queue_max=2)
    echo.attach("v4", FakeSock())
    for i in range(5):
        echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(seq=i), key=KEY, rx_rt_ns=1)
    assert echo.depth == 2
    assert echo.stats["echo_tx_dropped"] == 3
    assert echo.stats["echo_offered"] == 5


def test_policy_none_is_suppressed_not_lost(state) -> None:
    echo = EchoSender(state=state)
    echo.attach("v4", FakeSock())
    echo.suppress()
    assert echo.stats["echo_suppressed"] == 1
    assert echo.stats["echo_tx"] == 0


# ---------------------------------------------------------------------------------------
# 3. Stopping
# ---------------------------------------------------------------------------------------

def test_close_drops_the_queue_and_refuses_new_work(state) -> None:
    sock = FakeSock()
    echo = EchoSender(state=state)
    echo.attach("v4", sock)
    for i in range(3):
        echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(seq=i), key=KEY, rx_rt_ns=1)
    echo.close()

    assert echo.closed
    assert echo.depth == 0
    assert echo.stats["echo_tx_dropped"] == 3, "a stopped session's queue is counted, never silent"
    echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(), key=KEY, rx_rt_ns=1)
    assert echo.drain() == 0
    assert sock.sent == []


def test_echo_report_exposes_the_counters_the_status_page_needs(state) -> None:
    echo = EchoSender(state=state)
    echo.attach("v6", FakeSock())
    report = echo.report()
    assert report["families"] == ["v6"]
    for key in ("echo_tx", "echo_tx_dropped", "echo_suppressed", "echo_oversize", "echo_errors",
                "queue_depth", "closed"):
        assert key in report


# ---------------------------------------------------------------------------------------
# 4. The promise: ingest accounting is independent of the downlink
# ---------------------------------------------------------------------------------------

def test_a_stalled_echo_queue_cannot_change_ingest_accounting(tmp_path) -> None:
    """``accepted`` must mean "we have it", never "we tried".

    A full, never-drained echo queue is the worst case: the reply cannot be sent, so a naive
    implementation would either block the receive path or start dropping measurements. Neither may
    happen — the packets still reach the rings, and the drop is attributed to the echo path alone.
    """
    from src.analysis.counters import BucketCounter, InstrumentLedger
    from src.services.manager import SessionService
    from src.services.sessions import Admission, ModeRequest
    from src.state import InstrumentState as State
    from src.storage.db import init_db
    from src.storage.writer import Writer
    from src.udp.pinning import PinTable
    from src.udp.receiver import Ingest
    from src.udp.rings import RingSet

    db_path = str(tmp_path / "cd.sqlite3")
    init_db(db_path).close()
    writer = Writer(db_path, flush_interval_ms=20)
    writer.start()
    try:
        admission = Admission(max_sessions_global=2)
        admission.arm(
            ttl_s=600,
            max_sessions=1,
            byte_budget=10**9,
            allowed_modes=("audio",),
        )
        service = SessionService(admission=admission, writer=writer, master_key=KEY)
        payload, status = service.request_session(
            device_label="dev",
            client_id=1,
            modes=[ModeRequest(name="audio", families=("v4",), rate_hz=3, pkt_size=160)],
            duration_s=60,
        )
        assert status == 201, payload
        session = service.session(payload["session_id"])
        assert session is not None

        rings = RingSet()
        state = State()
        # queue_max=0-by-1 and no drain: every reply is refused.
        echo = EchoSender(state=state, queue_max=1)
        echo.attach("v4", FakeSock())
        ingest = Ingest(
            service=service,
            rings=rings,
            pins=PinTable(),
            counters=BucketCounter(writer=writer),
            state=state,
            ledger=InstrumentLedger(writer=writer),
            echo=echo,
        )
        ingest.track(session)

        sent = 20
        for seq in range(sent):
            wire = encode(
                Packet(
                    msg_type=MsgType.DATA,
                    session_id=session.session_id if hasattr(session, "session_id") else payload["session_id"],
                    seq=seq,
                    stream_id=1,
                    nonce=1,
                    send_ts_ns=1_700_000_000_000_000_000 + seq,
                    payload=b"z" * 160,
                ),
                session.key,
            )
            ingest.handle(wire, ("192.0.2.7", 40000), "v4", 1_700_000_000_000_000_000 + seq, None)

        assert ingest.stats.accepted == sent, "every accepted datagram must reach the rings"
        assert ingest.stats.rejected_protocol == 0
        report = ingest.session_report(payload["session_id"])
        assert report["streams"], "a stream must exist"
        assert report["streams"][0]["rx_total"] == sent
        # The echo path took the damage, and it says so.
        assert echo.stats["echo_tx_dropped"] == sent - 1
        assert echo.depth == 1
    finally:
        writer.stop()


def test_echo_policy_resolution_defaults_to_no_echo_for_unknown_streams() -> None:
    """An unknown stream id must never be guessed into an echo."""
    from src.udp.receiver import _echo_policy_for

    class Stream:
        stream_id = 1
        echo_policy = "all"

    class Session:
        streams = [Stream()]

    assert _echo_policy_for(Session(), 1) == "all"
    assert _echo_policy_for(Session(), 2) == "none"
    assert _echo_policy_for(object(), 1) == "none"


def test_peek_does_not_require_the_key() -> None:
    """The ingest path peeks before authenticating; the echo path must not change that."""
    wire = encode(make_packet(seq=5), KEY)
    head = peek(wire)
    assert head.seq == 5
    assert head.session_id == 0xDEADBEEFCAFEF00D


def test_the_status_report_carries_the_echo_counters(state) -> None:
    """If the downlink is not in /api/status, nobody can tell it apart from "not configured".

    This is a regression test for a silent no-op: the echo block was implemented and committed but
    the report edit never applied, so the deployed server showed no echo section at all and the
    only way to notice was to read the JSON by hand.
    """
    from src.udp.receiver import ReceiverLoop

    class NoIngest:
        instruments: dict = {}

    loop = ReceiverLoop(ingest=NoIngest(), host="127.0.0.1", port=0, v6_enabled=False)
    assert loop.report()["echo"] is None, "no sender must read as null, not as zeros"

    echo = EchoSender(state=state)
    echo.attach("v4", FakeSock())
    loop.echo = echo
    report = loop.report()["echo"]
    assert report is not None
    assert report["families"] == ["v4"]
    assert report["echo_tx"] == 0
    assert report["closed"] is False


def test_the_echo_ceiling_applies_per_family_not_across_both() -> None:
    """A shared bucket cut dual-family video to ~60% of its echoes.

    The setting documents "per family"; two families at 180 Hz is 360 replies/s, and a single 200/s
    bucket throttled v4 to 60% -- which the analyser would have reported as downlink silence that was
    entirely our own throttle.
    """
    v4, v6 = FakeSock(), FakeSock()
    echo = EchoSender(state=InstrumentState(), max_hz=200.0, queue_max=10000)
    echo.attach("v4", v4)
    echo.attach("v6", v6)
    for i in range(300):
        echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(seq=i), key=KEY, rx_rt_ns=1)
        echo.offer(family="v6", addr=("2001:db8::1", 1, 0, 0), pkt=make_packet(seq=i), key=KEY,
                   rx_rt_ns=1)

    sent = echo.drain(budget=10000)
    # Bounds, not exact counts: a token bucket refills while the loop runs, so the precise number is
    # timing-dependent. What matters is that each family got roughly its own ceiling and neither was
    # starved by the other -- with a shared bucket v4 would have received ~120.
    assert 190 <= len(v4.sent) <= 210, f"v4 got {len(v4.sent)}"
    assert 190 <= len(v6.sent) <= 210, f"v6 got {len(v6.sent)}"
    assert sent == len(v4.sent) + len(v6.sent)


def test_a_throttled_echo_is_counted_not_silent() -> None:
    """A silent throttle is indistinguishable from downlink loss at the client."""
    echo = EchoSender(state=InstrumentState(), max_hz=5.0, queue_max=100)
    echo.attach("v4", FakeSock())
    for i in range(20):
        echo.offer(family="v4", addr=("192.0.2.5", 1), pkt=make_packet(seq=i), key=KEY, rx_rt_ns=1)
    echo.drain(budget=100)
    assert echo.stats["echo_throttled"] == 1, "the drain stopped because of the ceiling, and says so"
    assert echo.stats["echo_tx"] == 5


def test_the_status_report_exposes_echo_throttled(state) -> None:
    echo = EchoSender(state=state)
    echo.attach("v4", FakeSock())
    assert "echo_throttled" in echo.report()
