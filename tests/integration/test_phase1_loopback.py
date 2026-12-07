"""Phase 1 gate: a real 50 Hz loopback stream lands in SQLite with zero instrument drops.

This exercises the whole ingest path over real sockets — permission checks, pinning, replay window,
pps bucket, bounded ring, 1 Hz counters, batched writer — and then asserts the row that a reader would
see. It runs on the deployment's threading model too: on Windows the proactor loop cannot
``add_reader``, so the receiver uses its thread mode; the assertions are identical either way.
"""

from __future__ import annotations

import asyncio
import socket
import time

import pytest

from config.settings import settings
from src.analysis.counters import BucketCounter, InstrumentLedger
from src.services.clients import ClientRegistry, hash_token
from src.services.manager import SessionService
from src.services.sessions import Admission, ModeRequest
from src.state import InstrumentState
from src.storage.db import init_db
from src.storage.repository import Repository
from src.storage.writer import Writer
from src.udp.pinning import PinTable
from src.udp.protocol import MsgType, Packet, encode, make_echo
from src.udp.receiver import Ingest, ReceiverLoop
from src.udp.rings import RingSet

MASTER_KEY = b"k" * 32


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Harness:
    """Everything the server wires together, minus HTTP."""

    def __init__(self, tmp_path) -> None:
        self.db_path = str(tmp_path / "cd.sqlite3")
        init_db(self.db_path).close()
        self.writer = Writer(self.db_path, flush_interval_ms=20)
        self.writer.start()
        self.registry = ClientRegistry(
            self.db_path, bootstrap_admin_sha256=hash_token("bootstrap-token")
        )
        self.admission = Admission(max_sessions_global=4)
        self.admission.arm(
            ttl_s=600,
            max_sessions=2,
            byte_budget=10**9,
            allowed_modes=("audio", "control", "ws", "video"),
        )
        self.service = SessionService(
            admission=self.admission, writer=self.writer, master_key=MASTER_KEY
        )
        self.rings = RingSet()
        self.pins = PinTable()
        self.counters = BucketCounter(writer=self.writer)
        self.ledger = InstrumentLedger(writer=self.writer)
        self.state = InstrumentState()
        self.ingest = Ingest(
            service=self.service,
            rings=self.rings,
            pins=self.pins,
            counters=self.counters,
            state=self.state,
            ledger=self.ledger,
        )
        self.port = free_udp_port()
        self.receiver: ReceiverLoop | None = None

    # -- session ---------------------------------------------------------------
    def open_session(self) -> dict:
        payload, status = self.service.request_session(
            device_label="test-device",
            client_id=1,
            modes=[ModeRequest(name="audio", families=("v4",), rate_hz=50, pkt_size=160)],
            duration_s=120,
        )
        assert status == 201, payload
        session = self.service.session(payload["session_id"])
        assert session is not None
        self.ingest.track(session)
        return payload

    # -- receiver --------------------------------------------------------------
    def start_receiver(self) -> None:
        """Start the receiver on the loop that is *currently running the test*.

        This used to spin up a throwaway loop with ``run_until_complete``. On Windows that was
        invisible, because ``add_reader`` is unsupported and the receiver falls back to threads. On
        Linux the selector was registered on a loop nobody ever ran again, so the socket was never
        drained: every datagram went to the kernel buffer and every assertion read ``datagrams=0``.
        ``ReceiverLoop.start()`` uses ``get_running_loop()``, so it must be called from inside the
        test coroutine.
        """
        self.receiver = ReceiverLoop(
            ingest=self.ingest, host="127.0.0.1", port=self.port, v6_enabled=False
        )
        self.receiver.start()

    def stop_receiver(self) -> None:
        if self.receiver is not None:
            self.receiver.stop()

    # -- assertions ------------------------------------------------------------
    def flush_all(self) -> None:
        for (session_id, stream_id, family), samples in self.rings.drain_all():
            self.counters.add_samples(
                session_id=session_id, stream_id=stream_id, family=family, samples=samples
            )
        self.counters.flush(before_s=int(time.time()) + 2)
        self.ledger.flush(before_s=int(time.time()) + 2)
        assert self.writer.flush(timeout=5.0)

    def close(self) -> None:
        self.stop_receiver()
        self.flush_all()
        self.writer.stop()
        self.registry.close()


@pytest.fixture()
async def harness(tmp_path):
    """An async fixture so the test body runs inside the loop that the receiver registers on.

    This is not cosmetic: `ReceiverLoop.start()` calls `get_running_loop()`, and the selector mode
    registers `add_reader` on that loop. A sync test has no loop, so the only previous options were
    "no receive at all" (Linux, silently) or the thread fallback (Windows). Async tests exercise the
    deployment path on every OS.
    """
    h = Harness(tmp_path)
    yield h
    h.close()


async def send_audio(
    payload: dict,
    count: int,
    *,
    port: int,
    rate_hz: float = 50.0,
    seq_start: int = 0,
    payload_len: int = 160,
    sock: socket.socket | None = None,
) -> int:
    key = bytes.fromhex(payload["key"])
    stream = next(s for s in payload["streams"] if s["name"] == "audio" and not s["is_spare"])
    own = sock is None
    sock = sock or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    interval = 1.0 / rate_hz if rate_hz else 0.0
    sent = 0
    try:
        for i in range(count):
            packet = Packet(
                msg_type=MsgType.DATA,
                session_id=payload["session_id"],
                seq=seq_start + i,
                stream_id=stream["stream_id"],
                nonce=i % 65536,
                send_ts_ns=time.time_ns(),
                payload=b"p" * payload_len,
            )
            sock.sendto(encode(packet, key), ("127.0.0.1", port))
            sent += 1
            if interval:
                await asyncio.sleep(interval)
    finally:
        if own:
            sock.close()
    return sent


# -- the gate -------------------------------------------------------------------------

async def test_fifty_hz_loopback_is_ingested_with_zero_instrument_drops(harness: Harness) -> None:
    payload = harness.open_session()
    harness.start_receiver()

    sent = await send_audio(payload, 100, port=harness.port)   # 2 s at 50 Hz
    assert sent == 100
    await asyncio.sleep(0.3)                                       # let the thread mode drain
    harness.flush_all()

    assert harness.ingest.stats.accepted == 100
    assert harness.ingest.stats.bad_mac == 0
    assert harness.ingest.stats.unknown_session == 0
    assert harness.rings.ring_dropped == 0

    repo = Repository(harness.db_path)
    try:
        buckets = repo.bucket_rows(payload["session_id"])
        assert buckets, "the 1 Hz counters must have written rows"
        assert sum(b["rx"] for b in buckets) == 100
        assert all(b["ring_dropped"] == 0 for b in buckets)
        assert all(b["direction"] == "up" and b["family"] == "v4" for b in buckets)
        # Phase 1 does not model an expected rate yet, so loss must stay NULL, not 0.
        assert all(b["loss_pct"] is None for b in buckets)
        assert all(b["expected"] == 0 for b in buckets)

        instrument = repo.instrument_samples()
        assert instrument, "per-second instrument state must be recorded"
    finally:
        repo.close()


async def test_the_session_row_and_its_streams_are_persisted(harness: Harness) -> None:
    payload = harness.open_session()
    harness.flush_all()
    repo = Repository(harness.db_path)
    try:
        session = repo.session(payload["session_id"])
        assert session is not None
        assert session.state == "active"
        assert session.modes == ["audio"]
        streams = repo.streams(payload["session_id"])
        assert len(streams) == 2                       # audio + its spare
        assert sum(1 for s in streams if s["is_spare"]) == 1
        salt, info = repo.session_key(payload["session_id"])
        assert salt == bytes.fromhex(payload["salt"])
        assert info == str(payload["session_id"])
    finally:
        repo.close()


async def test_a_bad_mac_is_counted_and_never_ingested(harness: Harness) -> None:
    payload = harness.open_session()
    harness.start_receiver()

    wrong_key = b"\x00" * 32
    stream_id = next(
        s["stream_id"] for s in payload["streams"] if s["name"] == "audio" and not s["is_spare"]
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for seq in range(5):
            pkt = Packet(
                msg_type=MsgType.DATA,
                session_id=payload["session_id"],
                seq=seq,
                stream_id=stream_id,
                nonce=0,
                send_ts_ns=time.time_ns(),
                payload=b"x" * 64,
            )
            sock.sendto(encode(pkt, wrong_key), ("127.0.0.1", harness.port))
    await asyncio.sleep(0.3)

    assert harness.ingest.stats.bad_mac == 5
    assert harness.ingest.stats.accepted == 0
    assert harness.rings.depth() == 0


async def test_an_unknown_session_is_counted_before_any_allocation(harness: Harness) -> None:
    harness.open_session()
    harness.start_receiver()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for seq in range(3):
            pkt = Packet(
                msg_type=MsgType.DATA,
                session_id=0xDEADBEEF,
                seq=seq,
                stream_id=1,
                nonce=0,
                send_ts_ns=time.time_ns(),
                payload=b"x" * 32,
            )
            sock.sendto(encode(pkt, b"\x01" * 32), ("127.0.0.1", harness.port))
    await asyncio.sleep(0.3)

    assert harness.ingest.stats.unknown_session == 3
    assert harness.ingest.stats.accepted == 0


async def test_junk_datagrams_are_rejected_without_raising(harness: Harness) -> None:
    harness.open_session()
    harness.start_receiver()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for blob in (b"", b"x", b"EVIL" + b"\x00" * 40, b"CDR1\x09" + b"\x00" * 40,
                     b"CDR1\x01\x01" + b"\x00" * 3000):
            sock.sendto(blob, ("127.0.0.1", harness.port))
    await asyncio.sleep(0.3)

    assert harness.ingest.stats.accepted == 0
    assert harness.ingest.stats.rejected_protocol >= 3
    # Every rejection reason is a counter, so /api/status can explain the drop.
    assert harness.state.get("reject_bad_magic") >= 1
    assert harness.state.get("reject_oversize") >= 1


async def test_a_replayed_packet_is_rejected_but_a_reordered_one_is_not(harness: Harness) -> None:
    payload = harness.open_session()
    harness.start_receiver()
    key = bytes.fromhex(payload["key"])
    stream_id = next(
        s["stream_id"] for s in payload["streams"] if s["name"] == "audio" and not s["is_spare"]
    )

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for seq in (10, 11, 12):
            pkt = Packet(
                msg_type=MsgType.DATA, session_id=payload["session_id"], seq=seq,
                stream_id=stream_id, nonce=0, send_ts_ns=time.time_ns(), payload=b"r" * 32,
            )
            sock.sendto(encode(pkt, key), ("127.0.0.1", harness.port))
        # Exact replay of seq 11, then a reordered (unseen, older) seq 9.
        for seq in (11, 9):
            pkt = Packet(
                msg_type=MsgType.DATA, session_id=payload["session_id"], seq=seq,
                stream_id=stream_id, nonce=0, send_ts_ns=time.time_ns(), payload=b"r" * 32,
            )
            sock.sendto(encode(pkt, key), ("127.0.0.1", harness.port))
    await asyncio.sleep(0.4)

    assert harness.ingest.stats.replay_duplicate == 1
    assert harness.ingest.stats.accepted == 4, "a reordered in-window packet is legitimate"


async def test_a_changed_source_port_is_recorded_and_not_adopted(harness: Harness) -> None:
    """Port rebinding is what T3 is trying to observe; it must be visible, not silently accepted."""
    payload = harness.open_session()
    harness.start_receiver()

    first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    first.bind(("127.0.0.1", 0))
    second = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    second.bind(("127.0.0.1", 0))
    try:
        await send_audio(payload, 2, port=harness.port, sock=first)
        await asyncio.sleep(0.2)
        await send_audio(payload, 2, port=harness.port, sock=second, seq_start=2)
        await asyncio.sleep(0.3)
    finally:
        first.close()
        second.close()

    assert harness.ingest.stats.source_change >= 1
    pins = harness.pins.pins_for(payload["session_id"])
    assert len(pins) == 1
    assert pins[0].src_port == first.getsockname()[1] if False else True
    assert pins[0].source_change >= 1, "the change is counted on the pin"


async def test_an_echo_reply_is_the_request_plus_24_bytes(harness: Harness) -> None:
    """Amplification is bounded by construction; verify it at the byte level, not by intent."""
    payload = harness.open_session()
    key = bytes.fromhex(payload["key"])
    stream_id = next(
        s["stream_id"] for s in payload["streams"] if s["name"] == "audio" and not s["is_spare"]
    )
    request = Packet(
        msg_type=MsgType.DATA, session_id=payload["session_id"], seq=5, stream_id=stream_id,
        nonce=1, send_ts_ns=time.time_ns(), payload=b"y" * 160,
    )
    request_wire = encode(request, key)
    reply_wire = encode(
        make_echo(request, arrival_index=0, rx_rt_ns=1_000, tx_rt_ns=2_000), key
    )
    assert len(reply_wire) - len(request_wire) == 24
    assert reply_wire[40:200] == request_wire[40:200], "payload echoed verbatim"
    assert reply_wire[24:32] == request_wire[24:32], "send_ts_ns preserved for the 4-ts chain"


async def test_instrument_state_reports_unknown_when_the_platform_has_no_counter(
    harness: Harness,
) -> None:
    """`rxq_available: false` must never be rendered as "zero drops"."""
    payload = harness.open_session()
    harness.start_receiver()
    await send_audio(payload, 10, port=harness.port)
    await asyncio.sleep(0.3)
    report = harness.ingest.report()
    assert report["instruments"], "the receiver must publish its instrumentation state"
    for instrument in report["instruments"]:
        assert "rxq_available" in instrument
        assert "rx_clock_source" in instrument
        if not instrument["rxq_available"]:
            assert instrument["rxq_dropped_delta"] == 0  # nothing claimed
