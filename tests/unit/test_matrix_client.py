"""The harness's own integrity: strict families, honest stalls, and an append-only ledger.

These tests exist because a measurement client is the easiest place in the whole system to
manufacture a finding:

* If it silently falls back from v6 to v4, "v6 is clean" becomes unfalsifiable.
* If it absorbs its own descheduling, the server's silence is blamed on the path.
* If the ledger is buffered in memory, a crash leaves no evidence and the run must be repeated —
  which is how two iterations get silently pooled.

Everything here runs against an injected clock and a fake socket, so the tests are deterministic and
never touch the network.
"""

from __future__ import annotations

import json

import pytest

from tools.matrix.client import (
    CellSpec,
    FamilyChannel,
    Ledger,
    MatrixClient,
    StreamSpec,
)

KEY = b"matrix-test-key" * 2


class FakeClock:
    """A monotonic clock that only moves when something sleeps."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.ns = int(start * 1e9)

    def __call__(self) -> float:
        return self.now

    def mono_ns(self) -> int:
        return self.ns

    def wall_ns(self) -> int:
        return 1_700_000_000_000_000_000 + self.ns

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.ns += int(seconds * 1e9)

    def jump(self, seconds: float) -> None:
        """Simulate a suspend / long deschedule: time passes with no sleep call."""
        self.now += seconds
        self.ns += int(seconds * 1e9)


class FakeSock:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.inbox: list[bytes] = []
        self.closed = False

    def send(self, data: bytes) -> int:
        self.sent.append(data)
        return len(data)

    def recv(self, _n: int) -> bytes:
        if not self.inbox:
            raise TimeoutError
        return self.inbox.pop(0)

    def close(self) -> None:
        self.closed = True


def make_client(tmp_path, clock, families=("v4",), rate_hz=50.0) -> tuple[MatrixClient, FakeSock]:
    ledger = Ledger(str(tmp_path / "cell.jsonl"), flush_every=1)
    ledger.__enter__()
    client = MatrixClient(
        key=KEY,
        streams=[StreamSpec(stream_id=1, name="audio", families=families, rate_hz=rate_hz,
                            pkt_size=160)],
        host="192.0.2.1",
        port=8443,
        ledger=ledger,
        clock=clock,
        sleeper=clock.sleep,
        mono_ns=clock.mono_ns,
        wall_ns=clock.wall_ns,
    )
    sock = FakeSock()
    for family in families:
        client.channels[family] = FamilyChannel(family, sock)  # type: ignore[arg-type]
    client.session_id = 42
    return client, sock


# ---------------------------------------------------------------------------------------
# Strict family binding
# ---------------------------------------------------------------------------------------

def test_a_v4_only_cell_cannot_send_on_v6(tmp_path) -> None:
    """Silent fallback is the bug this guards against: it makes "v6 is clean" unfalsifiable."""
    clock = FakeClock()
    client, _ = make_client(tmp_path, clock, families=("v4",))
    assert client.bound_families() == ("v4",)

    stream = client.streams[0]
    with pytest.raises(RuntimeError, match="refusing to send on v6"):
        client.send_one(stream, "v6")
    client.close()


def test_a_dual_cell_binds_both_and_keeps_them_separate(tmp_path) -> None:
    clock = FakeClock()
    ledger = Ledger(str(tmp_path / "dual.jsonl"), flush_every=1)
    ledger.__enter__()
    client = MatrixClient(
        key=KEY,
        streams=[StreamSpec(stream_id=1, name="audio", families=("v4", "v6"), rate_hz=50, pkt_size=160)],
        host="192.0.2.1",
        port=8443,
        ledger=ledger,
        clock=clock,
        sleeper=clock.sleep,
        mono_ns=clock.mono_ns,
        wall_ns=clock.wall_ns,
    )
    client.channels["v4"] = FamilyChannel("v4", FakeSock())  # type: ignore[arg-type]
    client.channels["v6"] = FamilyChannel("v6", FakeSock())  # type: ignore[arg-type]
    client.session_id = 1

    client.send_one(client.streams[0], "v4")
    client.send_one(client.streams[0], "v6")
    # Sequence numbers are per stream AND family: the server's replay window is per lane, so a
    # shared counter would look like reordering on both.
    assert client.seq[(1, "v4")] == 1
    assert client.seq[(1, "v6")] == 1
    client.close()


def test_a_cell_with_no_families_is_refused_at_construction() -> None:
    with pytest.raises(ValueError):
        CellSpec(cell_id="x", mode="audio", families=())


# ---------------------------------------------------------------------------------------
# Honest stalls
# ---------------------------------------------------------------------------------------

def test_a_deschedule_is_recorded_as_ours_not_the_paths(tmp_path) -> None:
    """A 2 s jump must produce a `stall` record, because otherwise it looks like silence."""
    clock = FakeClock()
    client, _ = make_client(tmp_path, clock, rate_hz=10.0)
    stream = client.streams[0]

    # Send once, then jump the clock past the stall threshold without sleeping.
    client.send_one(stream, "v4")
    clock.jump(2.0)

    client._send_loop(stream, "v4", deadline=clock.now + 0.05)

    records = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    stalls = [r for r in records if r["t"] == "stall"]
    assert stalls, "a 2 s deschedule must be recorded, not absorbed"
    assert stalls[0]["late_ms"] >= 250
    assert stalls[0]["where"] == "send"
    assert client.stalls >= 1
    client.close()


def test_normal_pacing_records_no_stalls(tmp_path) -> None:
    clock = FakeClock()
    client, sock = make_client(tmp_path, clock, rate_hz=10.0)
    client._send_loop(client.streams[0], "v4", deadline=clock.now + 1.0)

    records = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    assert [r for r in records if r["t"] == "stall"] == []
    sends = [r for r in records if r["t"] == "send"]
    assert 9 <= len(sends) <= 11, f"10 Hz for 1 s should be ~10 datagrams, got {len(sends)}"
    assert len(sock.sent) == len(sends)
    client.close()


# ---------------------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------------------

def test_every_send_line_carries_what_the_analyser_needs(tmp_path) -> None:
    clock = FakeClock()
    client, _ = make_client(tmp_path, clock)
    client.send_one(client.streams[0], "v4")

    record = json.loads(open(client.ledger.path, encoding="utf-8").readline())
    for field in ("t", "mono_ns", "wall_ns", "family", "stream_id", "seq", "bytes"):
        assert field in record, f"{field} is needed to align client and server timelines"
    client.close()


def test_the_ledger_is_flushed_so_a_crash_leaves_evidence(tmp_path) -> None:
    ledger = Ledger(str(tmp_path / "flush.jsonl"), flush_every=1)
    ledger.__enter__()
    ledger.write({"t": "send", "seq": 1})
    # Readable from a *second* handle while the first is still open: nothing is sitting in a buffer.
    with open(ledger.path, encoding="utf-8") as fh:
        assert json.loads(fh.readline())["seq"] == 1
    ledger.close()


def test_writing_to_a_closed_ledger_raises_rather_than_discarding(tmp_path) -> None:
    ledger = Ledger(str(tmp_path / "closed.jsonl"))
    with pytest.raises(RuntimeError):
        ledger.write({"t": "send"})


# ---------------------------------------------------------------------------------------
# Echo accounting
# ---------------------------------------------------------------------------------------

def test_echoes_are_matched_to_their_send_by_stream_and_seq(tmp_path) -> None:
    from src.udp.protocol import Packet, MsgType, encode, make_echo

    clock = FakeClock()
    client, sock = make_client(tmp_path, clock)
    stream = client.streams[0]
    client.send_one(stream, "v4")

    request = Packet(
        msg_type=MsgType.DATA,
        session_id=42,
        seq=1,
        stream_id=1,
        nonce=0,
        send_ts_ns=clock.wall_ns(),
        payload=b"\x01" * 160,
    )
    reply = make_echo(request, arrival_index=1, rx_rt_ns=1, tx_rt_ns=2)
    sock.inbox.append(encode(reply, KEY))

    import threading

    thread = threading.Thread(target=client._echo_loop, args=("v4",), daemon=True)
    thread.start()
    clock.sleep(0.01)
    client._stop.set()
    thread.join(timeout=2.0)

    records = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    echoes = [r for r in records if r["t"] == "echo"]
    assert len(echoes) == 1
    assert echoes[0]["seq"] == 1
    assert echoes[0]["rtt_ns"] >= 0
    assert "server_hold_us" in echoes[0]
    client.close()


def test_a_tampered_echo_is_counted_separately_from_a_missing_one(tmp_path) -> None:
    """'The reply was forged' and 'the reply never came' must never share a counter."""
    from src.udp.protocol import Packet, MsgType, encode

    clock = FakeClock()
    client, sock = make_client(tmp_path, clock)
    packet = Packet(
        msg_type=MsgType.DATA, session_id=42, seq=1, stream_id=1, nonce=0,
        send_ts_ns=1, payload=b"x" * 160,
    )
    wire = bytearray(encode(packet, KEY))
    wire[-1] ^= 0xFF  # flip a payload bit: MAC must fail
    sock.inbox.append(bytes(wire))

    import threading

    thread = threading.Thread(target=client._echo_loop, args=("v4",), daemon=True)
    thread.start()
    clock.sleep(0.01)
    client._stop.set()
    thread.join(timeout=2.0)

    assert client.channels["v4"].echo_bad_mac == 1
    assert client.channels["v4"].echoes == 0
    client.close()


def test_a_suppression_window_creates_a_ledger_hole_not_a_stall_claim(tmp_path) -> None:
    """The gate's instrument: silence with the process alive must be a hole, never a stall.

    A `stall` record means the process was not scheduled; a suppression is deliberate. Conflating them
    would let the agent blame its own injected silence on the machine, and the gate would pass for the
    wrong reason.
    """
    clock = FakeClock()
    client, sock = make_client(tmp_path, clock, rate_hz=10.0)
    stream = client.streams[0]
    client.suppress_until = clock.now + 1.0

    client._send_loop(stream, "v4", deadline=clock.now + 1.0)

    records = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    assert [r for r in records if r["t"] == "send"] == [], "nothing may be sent while suppressed"
    assert [r for r in records if r["t"] == "stall"] == [], "suppression is not a deschedule"
    assert sock.sent == []
    client.close()


def test_sending_resumes_after_the_suppression_window(tmp_path) -> None:
    clock = FakeClock()
    client, sock = make_client(tmp_path, clock, rate_hz=10.0)
    stream = client.streams[0]
    client.suppress_until = clock.now + 0.5
    client._send_loop(stream, "v4", deadline=clock.now + 1.0)

    sends = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    assert len([r for r in sends if r["t"] == "send"]) > 0
    assert len(sock.sent) > 0
    client.close()


def test_resuming_after_suppression_does_not_burst(tmp_path) -> None:
    """The pacer must not repay skipped slots. A 5 s pause once produced a 300-packet burst.

    That burst would be read as a rate spike by the very measurement the suppression instruments.
    """
    clock = FakeClock()
    client, _ = make_client(tmp_path, clock, rate_hz=10.0)
    stream = client.streams[0]
    client.suppress_until = clock.now + 1.0

    client._send_loop(stream, "v4", deadline=clock.now + 1.5)

    sends = [json.loads(line) for line in open(client.ledger.path, encoding="utf-8")]
    sends = [r for r in sends if r["t"] == "send"]
    # 0.5 s at 10 Hz is ~5 datagrams. A catch-up burst would be ~10x that.
    assert 3 <= len(sends) <= 8, f"expected a clean resume, got {len(sends)} sends"
    client.close()


def test_the_expected_reply_is_registered_before_the_datagram_is_sent() -> None:
    """The server can echo in tens of microseconds; the reply must never beat its own reservation.

    Measured on loopback before this fix: 10 of 608 replies were unmatched, each one leaving a stale
    entry behind and making the downlink look worse than it was.
    """
    import inspect

    from tools.matrix import client as client_module

    source = inspect.getsource(client_module.MatrixClient.send_one)
    note = source.index("note_sent")
    send = source.index(".send(wire)")
    assert note < send, "the reservation must happen before the send, not after it"
    # A failed send must not leave the reservation behind.
    assert "take_outstanding" in source[source.index("except OSError:"):]
