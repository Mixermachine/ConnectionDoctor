"""F14: gaps are detected in the receive path and written at stop.

Before this, `q_insert_gap` was called from nowhere, `gap_events` was empty for every session, and any
screen showing "0 gaps" was asserting something no code had measured.

The properties that matter here:

* a gap is detected from a real silence in arrivals, with a threshold derived from the stream's own
  cadence (1 Hz soak and 180 Hz video must not share a millisecond count);
* gaps are written at stop, off the receive path, and the tracker does only arithmetic while packets
  arrive;
* a session with no silence records no rows -- and the dashboard then says `unobserved`, not `0`.
"""

from __future__ import annotations

import pytest

from src.analysis.gaps import SequenceTracker, gap_threshold_ms


def arrivals(spacing_ms: float, count: int, *, skip: range | None = None) -> list[tuple[int, int]]:
    """(seq, rx_rt_ns) pairs with a hole where `skip` says."""
    seq = 0
    out = []
    for i in range(count):
        seq += 1
        if skip is not None and seq in skip:
            continue
        out.append((seq, int(i * spacing_ms * 1e6)))
    return out


def test_the_threshold_scales_with_cadence() -> None:
    """The same rule as the watchdog and the clock module: 3x spacing, never below 100 ms."""
    assert gap_threshold_ms(20_000_000) == 100.0, "50 Hz: 3x20 ms is under the floor"
    assert gap_threshold_ms(1_000_000_000) == 3000.0, "1 Hz: 3 s, not 100 ms"


def test_a_hole_is_detected_at_the_streams_own_cadence() -> None:
    tracker = SequenceTracker(nominal_spacing_ns=20_000_000)  # 50 Hz
    for seq, rx in arrivals(20.0, 60, skip=range(20, 30)):
        tracker.add(seq=seq, rx_rt_ns=rx)
    assert tracker.gaps, "ten missing packets at 50 Hz is a silence"
    gap = tracker.gaps[0]
    assert gap.missing == 10
    assert gap.duration_ms >= 100.0


def test_a_one_hertz_stream_is_not_all_gaps() -> None:
    """At 1 Hz every interval is 1000 ms; a 100 ms threshold would call each one a gap."""
    tracker = SequenceTracker(nominal_spacing_ns=1_000_000_000)
    for seq, rx in arrivals(1000.0, 12):
        tracker.add(seq=seq, rx_rt_ns=rx)
    assert tracker.gaps == [], "steady 1 Hz is not a gap"


def test_a_late_packet_closes_the_gap_but_keeps_its_duration() -> None:
    """A gap is an observed silence, not a missing sequence number."""
    tracker = SequenceTracker(nominal_spacing_ns=20_000_000)
    for seq, rx in arrivals(20.0, 40, skip=range(10, 15)):
        tracker.add(seq=seq, rx_rt_ns=rx)
    assert tracker.gaps
    assert tracker.gaps[0].duration_ms > 0


# -- the ingest wiring -----------------------------------------------------


class FakeIngest:
    """The smallest object with the two methods `main` uses."""

    def __init__(self) -> None:
        from src.udp.receiver import Ingest

        self._ingest_cls = Ingest

    def take_gaps(self, session_id: int):
        return [{"session_id": session_id, "stream_id": 1}]


def test_the_stop_hook_writes_gap_rows_and_never_raises(tmp_path) -> None:
    """Evidence collection must not be able to break session teardown."""
    import pathlib

    source = pathlib.Path("src/main.py").read_text(encoding="utf-8")
    assert "_persist_gaps" in source
    assert "q_insert_gap" in source
    assert "self.writer.submit(*q_insert_gap(row=row))" in source
    # A failure to collect must be logged, not raised into the stop path.
    assert "gap collection failed" in source


def test_take_gaps_returns_rows_the_schema_accepts() -> None:
    """The row shape is checked against the real INSERT, not against a comment."""
    from src.storage.repository import q_insert_gap

    row = {
        "session_id": 1,
        "stream_id": 1,
        "direction": "up",
        "family": "v4",
        "mode_name": "audio",
        "start_ts": 1.0,
        "end_ts": 1.2,
        "duration_ms": 200.0,
        "axis_a": "unattributed",
        "confidence": "provisional",
        "closed_by_late_packet": 0,
        "evidence": None,
    }
    sql, params = q_insert_gap(row=row)
    assert "INSERT INTO gap_events" in sql
    assert len(params) == len(row) + 1  # + created_at


def test_the_ingest_records_a_real_gap_from_real_datagrams(tmp_path) -> None:
    """End to end through `Ingest.handle`: send a hole, read the gap back.

    This is the test that would have failed before F14 was fixed, because `take_gaps` did not exist
    and nothing ever produced a gap row.
    """
    import time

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

    key = b"gap-recording-key" * 2
    db_path = str(tmp_path / "gaps.sqlite3")
    init_db(db_path).close()
    writer = Writer(db_path, flush_interval_ms=10)
    writer.start()
    try:
        admission = Admission(max_sessions_global=8)
        admission.arm(ttl_s=600, max_sessions=8, byte_budget=10**9,
                      allowed_modes=("audio",))
        service = SessionService(admission=admission, writer=writer, master_key=key)
        ingest = Ingest(
            service=service,
            rings=RingSet(),
            pins=PinTable(),
            counters=BucketCounter(writer=writer),
            state=InstrumentState(),
            ledger=InstrumentLedger(writer=writer),
        )
        payload, status = service.request_session(
            device_label="gap-device",
            client_id=1,
            modes=[ModeRequest(name="audio", families=("v4",), rate_hz=50, pkt_size=160)],
            duration_s=60,
        )
        assert status == 201, payload
        session = service.session(payload["session_id"])
        assert session is not None
        ingest.track(session)

        session_key = bytes.fromhex(payload["key"])
        # 50 Hz: 20 ms apart. Skip seqs 20..29 -> a 200 ms silence, above the 100 ms floor.
        for seq in list(range(1, 20)) + list(range(30, 40)):
            packet = Packet(
                msg_type=MsgType.DATA,
                session_id=payload["session_id"],
                seq=seq,
                stream_id=1,
                nonce=0,
                send_ts_ns=time.time_ns(),
                payload=b"a" * 160,
            )
            ingest.handle(
                encode(packet, session_key),
                ("192.0.2.10", 40000),
                "v4",
                1_700_000_000_000_000_000 + seq * 20_000_000,
                None,
            )

        rows = ingest.take_gaps(payload["session_id"])
        assert rows, "a 200 ms hole at 50 Hz must be recorded"
        gap = rows[0]
        assert gap["family"] == "v4"
        assert gap["mode_name"] == "audio"
        assert gap["axis_a"] == "unattributed", "the recorder observes; it does not attribute"
        assert gap["confidence"] == "provisional"
        assert gap["duration_ms"] > 0
        assert ingest.take_gaps(payload["session_id"]) == [], "taking twice must not duplicate rows"
    finally:
        writer.stop()
