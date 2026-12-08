"""Phase 2 gate: every way a datagram can be wrong, with the counter it must move.

These run against `Ingest.handle` directly rather than over sockets: the cases are about decisions,
not about the kernel, and a test that needs a live socket to prove "a tampered MAC is refused" is a
test that will flake on a busy machine.

The rule for every case: **the expected counter moves, and nothing else does.** A rejection that
still increments a bucket is worse than an acceptance, because the number looks fine.
"""

from __future__ import annotations

import time

import pytest

from src.analysis.counters import BucketCounter, InstrumentLedger
from src.services.manager import SessionService
from src.services.sessions import Admission, ModeRequest
from src.state import InstrumentState
from src.storage.db import init_db
from src.storage.writer import Writer
from src.udp.pinning import PinTable
from src.udp.protocol import MsgType, Packet, encode
from src.udp.receiver import Ingest
from src.udp.rings import RingSet

KEY = b"fault-injection-key" * 2


class Bench:
    def __init__(self, tmp_path) -> None:
        self.db_path = str(tmp_path / "fi.sqlite3")
        init_db(self.db_path).close()
        self.writer = Writer(self.db_path, flush_interval_ms=10)
        self.writer.start()
        self.admission = Admission(max_sessions_global=8)
        self.admission.arm(
            ttl_s=600,
            max_sessions=8,
            byte_budget=10**9,
            allowed_modes=("audio", "soak", "video"),
        )
        self.service = SessionService(admission=self.admission, writer=self.writer,
                                      master_key=KEY)
        self.rings = RingSet()
        self.state = InstrumentState()
        self.ingest = Ingest(
            service=self.service,
            rings=self.rings,
            pins=PinTable(),
            counters=BucketCounter(writer=self.writer),
            state=self.state,
            ledger=InstrumentLedger(writer=self.writer),
        )

    def session(self, *, families=("v4",), rate_hz=50, name="audio") -> dict:
        payload, status = self.service.request_session(
            device_label="fi-device",
            client_id=1,
            modes=[ModeRequest(name=name, families=families, rate_hz=rate_hz, pkt_size=160)],
            duration_s=60,
        )
        assert status == 201, payload
        session = self.service.session(payload["session_id"])
        assert session is not None
        self.ingest.track(session)
        return payload

    def wire(self, session: dict, seq: int, **overrides) -> bytes:
        packet = Packet(
            msg_type=overrides.get("msg_type", MsgType.DATA),
            session_id=overrides.get("session_id", session["session_id"]),
            seq=seq,
            stream_id=overrides.get("stream_id", 1),
            nonce=overrides.get("nonce", 0),
            send_ts_ns=overrides.get("send_ts_ns", 1_700_000_000_000_000_000 + seq),
            payload=overrides.get("payload", b"a" * 160),
        )
        key = overrides.get("key", bytes.fromhex(session["key"]))
        return encode(packet, key)

    def feed(self, data: bytes, *, family: str = "v4", addr=("192.0.2.10", 40000)) -> None:
        self.ingest.handle(data, addr, family, 1_700_000_000_000_000_000, None)

    def rx_total(self, session: dict) -> int:
        report = self.ingest.session_report(session["session_id"])
        return sum(int(s["rx_total"]) for s in report["streams"])

    def close(self) -> None:
        self.writer.stop()


@pytest.fixture()
def bench(tmp_path):
    b = Bench(tmp_path)
    try:
        yield b
    finally:
        b.close()


# ---------------------------------------------------------------------------------------
# Authenticity
# ---------------------------------------------------------------------------------------

def test_a_tampered_mac_is_refused_and_counted_as_such(bench: Bench) -> None:
    session = bench.session()
    wire = bytearray(bench.wire(session, seq=1))
    wire[-1] ^= 0xFF
    bench.feed(bytes(wire))
    assert bench.ingest.stats.bad_mac == 1
    assert bench.ingest.stats.accepted == 0
    assert bench.rx_total(session) == 0, "a forged datagram must not reach a bucket"


def test_a_wrong_key_is_a_bad_mac_not_a_protocol_error(bench: Bench) -> None:
    session = bench.session()
    bench.feed(bench.wire(session, seq=1, key=b"x" * 32))
    assert bench.ingest.stats.bad_mac == 1
    assert bench.ingest.stats.rejected_protocol == 0


def test_an_unknown_session_is_counted_and_allocates_nothing(bench: Bench) -> None:
    session = bench.session()
    bench.feed(bench.wire(session, seq=1, session_id=0xFFFF_FFFF_FFFF_FFFF))
    assert bench.ingest.stats.unknown_session == 1
    assert bench.ingest.stats.accepted == 0


# ---------------------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------------------

def test_a_duplicate_seq_is_refused_without_double_counting(bench: Bench) -> None:
    session = bench.session()
    bench.feed(bench.wire(session, seq=5))
    bench.feed(bench.wire(session, seq=5))
    assert bench.ingest.stats.accepted == 1
    assert bench.ingest.stats.replay_duplicate == 1
    assert bench.rx_total(session) == 1


def test_a_very_old_seq_is_refused(bench: Bench) -> None:
    session = bench.session()
    for seq in range(1, 200):
        bench.feed(bench.wire(session, seq=seq))
    accepted_before = bench.ingest.stats.accepted
    bench.feed(bench.wire(session, seq=1))
    assert bench.ingest.stats.replay_too_old + bench.ingest.stats.replay_duplicate >= 1
    assert bench.ingest.stats.accepted == accepted_before


def test_the_same_seq_on_two_families_is_not_a_duplicate(bench: Bench) -> None:
    """The replay window is per stream AND family: v4 and v6 number their own lanes."""
    session = bench.session(families=("v4", "v6"))
    bench.feed(bench.wire(session, seq=5), family="v4")
    bench.feed(bench.wire(session, seq=5), family="v6")
    assert bench.ingest.stats.accepted == 2
    assert bench.ingest.stats.replay_duplicate == 0


# ---------------------------------------------------------------------------------------
# Shape and admission
# ---------------------------------------------------------------------------------------

def test_an_oversize_datagram_is_refused(bench: Bench) -> None:
    session = bench.session()
    # 40 B header + 1300 B payload exceeds the 1200 B ceiling and must not be encoded or accepted.
    with pytest.raises(Exception):
        bench.wire(session, seq=1, payload=b"z" * 1300)


def test_a_stopped_session_takes_no_more_traffic(bench: Bench) -> None:
    session = bench.session()
    bench.feed(bench.wire(session, seq=1))
    bench.service.admission.stop_session(session["session_id"])
    bench.feed(bench.wire(session, seq=2))
    assert bench.ingest.stats.accepted == 1
    assert bench.ingest.stats.inactive_session >= 1


def test_a_burst_above_the_pps_budget_is_rate_limited_and_counted(bench: Bench) -> None:
    """Nominal 50 Hz with a 4x budget: 300 datagrams back-to-back must not all be accepted."""
    session = bench.session(rate_hz=50)
    for seq in range(1, 301):
        bench.feed(bench.wire(session, seq=seq))
    assert bench.ingest.stats.rate_limited > 0, "a 300-packet burst must trip the pps bucket"
    assert bench.ingest.stats.accepted < 300
    assert bench.ingest.stats.rate_limited + bench.ingest.stats.accepted == 300, (
        "every datagram must be either accepted or counted as rate-limited, never silently lost"
    )


# ---------------------------------------------------------------------------------------
# Isolation: sessions, streams, families
# ---------------------------------------------------------------------------------------

def test_two_sessions_sharing_a_source_port_do_not_cross_talk(bench: Bench) -> None:
    """The most dangerous bug class: session A's packets counted against session B."""
    first = bench.session()
    second = bench.session()
    for seq in range(1, 11):
        bench.feed(bench.wire(first, seq=seq))
    for seq in range(1, 6):
        bench.feed(bench.wire(second, seq=seq))
    assert bench.rx_total(first) == 10
    assert bench.rx_total(second) == 5


def test_a_v6_datagram_on_a_v4_only_stream_is_not_counted_as_v4(bench: Bench) -> None:
    """H8: the family is a control variable, so a stray family must not enter the cell's numbers."""
    session = bench.session(families=("v4",))
    bench.feed(bench.wire(session, seq=1), family="v4")
    bench.feed(bench.wire(session, seq=2), family="v6")

    report = bench.ingest.session_report(session["session_id"])
    by_family = {s["family"]: s["rx_total"] for s in report["streams"]}
    assert by_family.get("v4") == 1
    assert by_family.get("v6", 0) == 0, (
        "a v6 datagram was counted on a v4-only stream; the v4-only cell is then not a control"
    )


def test_an_unknown_stream_id_does_not_invent_a_stream(bench: Bench) -> None:
    session = bench.session()
    bench.feed(bench.wire(session, seq=1))
    bench.feed(bench.wire(session, seq=2, stream_id=99))
    report = bench.ingest.session_report(session["session_id"])
    assert [s["stream_id"] for s in report["streams"]] == [1], (
        "a datagram naming an unallocated stream created one; per-stream attribution is now wrong"
    )
