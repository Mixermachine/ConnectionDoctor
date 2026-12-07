"""Phase 1 gate: admission is fail-closed and every grant rule is enforced server-side."""

from __future__ import annotations

import pytest

from src.services.sessions import (
    Admission,
    AdmissionError,
    ModeRequest,
    RegistrationError,
    allocate_streams,
    derive_session_key,
    hkdf_sha256,
    validate_modes,
)


def audio(**kw) -> ModeRequest:
    base = dict(name="audio", families=("v4", "v6"), rate_hz=50, pkt_size=160)
    base.update(kw)
    return ModeRequest(**base)


def armed(**kw) -> Admission:
    a = Admission()
    a.arm(
        ttl_s=kw.pop("ttl_s", 900),
        max_sessions=kw.pop("max_sessions", 2),
        byte_budget=kw.pop("byte_budget", 4_000_000_000),
        allowed_modes=kw.pop("allowed_modes", ("audio", "control", "ws", "video", "soak",
                                               "mapping", "load")),
        allowed_devices=kw.pop("allowed_devices", ()),
        allow_soak=kw.pop("allow_soak", False),
    )
    return a


# -- fail closed ----------------------------------------------------------------------

def test_boots_closed_and_refuses_requests() -> None:
    a = Admission()
    assert a.snapshot()["state"] == "closed"
    with pytest.raises(AdmissionError) as excinfo:
        a.request_session(device_label="d", client_id=1, modes=[audio()], duration_s=60)
    assert excinfo.value.status == 503
    assert excinfo.value.code == "closed"


def test_arm_makes_the_state_explicitly_armed() -> None:
    a = armed()
    assert a.armed
    snap = a.snapshot()
    assert snap["state"] == "armed"
    assert snap["grant"]["allowed_modes"]


def test_disarm_returns_to_closed_and_denies_pending() -> None:
    a = armed(allowed_modes=("audio", "load"))
    req = a.request_session(device_label="d", client_id=1, modes=[audio(name="load")],
                            duration_s=60)
    assert req.state == "pending"
    a.disarm()
    assert not a.armed
    assert a.requests[req.request_id].state == "denied"


# -- mode rules -----------------------------------------------------------------------

def test_default_modes_auto_approve() -> None:
    a = armed()
    req = a.request_session(
        device_label="d", client_id=1,
        modes=[audio(), ModeRequest(name="control"), ModeRequest(name="ws")],
        duration_s=300,
    )
    assert req.state == "approved"
    assert "auto-approved" in (req.reason or "")


@pytest.mark.parametrize("mode", ["load", "mapping"])
def test_load_and_mapping_never_auto_approve(mode: str) -> None:
    """The two modes that can generate real traffic or disturb a live call need a human."""
    a = armed()
    req = a.request_session(device_label="d", client_id=1, modes=[audio(name=mode)],
                            duration_s=60)
    assert req.state == "pending"


def test_a_mode_outside_the_grant_is_a_403_not_a_hang() -> None:
    a = armed(allowed_modes=("audio", "control", "ws"))
    with pytest.raises(AdmissionError) as excinfo:
        a.request_session(device_label="d", client_id=1, modes=[audio(name="video")],
                          duration_s=60)
    assert excinfo.value.status == 403
    assert excinfo.value.code == "mode_not_granted"
    assert not a.requests, "a refused request must not appear as pending work"


def test_device_allow_list_is_enforced() -> None:
    a = armed(allowed_devices=("owner-laptop",))
    with pytest.raises(AdmissionError) as excinfo:
        a.request_session(device_label="someone-else", client_id=1, modes=[audio()],
                          duration_s=60)
    assert excinfo.value.status == 403
    assert excinfo.value.code == "device_not_granted"
    ok = a.request_session(device_label="owner-laptop", client_id=1, modes=[audio()],
                           duration_s=60)
    assert ok.state == "approved"


# -- limits ---------------------------------------------------------------------------

def test_session_limit_is_enforced() -> None:
    a = armed(max_sessions=1)
    a.request_session(device_label="d", client_id=1, modes=[audio()], duration_s=60)
    from src.services.sessions import Session

    a.add_session(
        Session(
            session_id=1, device_label="d", client_id=1, modes=["audio"], streams=[],
            key=b"k", salt=b"s", created_at=0.0, duration_s=60, byte_budget=1, grant_id="g",
        )
    )
    with pytest.raises(AdmissionError) as excinfo:
        a.request_session(device_label="d", client_id=1, modes=[audio()], duration_s=60)
    assert excinfo.value.status == 429


def test_byte_budget_is_a_pre_flight_refusal_not_a_surprise() -> None:
    a = armed(byte_budget=1_000, max_sessions=4)
    with pytest.raises(AdmissionError) as excinfo:
        a.request_session(device_label="d", client_id=1, modes=[audio()], duration_s=3600)
    assert excinfo.value.code == "byte_budget"
    assert excinfo.value.status == 413


def test_duration_is_capped_at_six_hours_without_a_soak_grant() -> None:
    a = armed()
    req = a.request_session(device_label="d", client_id=1, modes=[audio()],
                            duration_s=10 * 3600)
    assert req.duration_s == 6 * 3600


def test_a_soak_grant_lifts_the_cap_to_25_hours() -> None:
    a = armed(allow_soak=True)
    req = a.request_session(
        device_label="d", client_id=1,
        modes=[ModeRequest(name="soak"), ModeRequest(name="control")],
        duration_s=24 * 3600,
        max_duration_s=6 * 3600,
        max_duration_soak_s=25 * 3600,
    )
    assert req.duration_s == 24 * 3600


# -- expiry and kill ------------------------------------------------------------------

def test_pending_requests_expire_after_60_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    a = armed(allowed_modes=("audio", "load"))
    req = a.request_session(device_label="d", client_id=1, modes=[audio(name="load")],
                            duration_s=60)
    import src.services.sessions as sessions_mod

    real_time = sessions_mod.time.time
    monkeypatch.setattr(sessions_mod.time, "time", lambda: real_time() + 61)
    a._expire()
    assert a.requests[req.request_id].state == "expired"


def test_grant_expiry_denies_pending_but_does_not_truncate_a_running_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = armed(ttl_s=10, allowed_modes=("audio", "load"))
    from src.services.sessions import Session

    a.add_session(
        Session(
            session_id=7, device_label="d", client_id=1, modes=["audio"], streams=[],
            key=b"k", salt=b"s", created_at=0.0, duration_s=3600, byte_budget=1, grant_id="g",
        )
    )
    pending = a.request_session(device_label="d", client_id=2, modes=[audio(name="load")],
                                duration_s=60)
    assert pending.state == "pending"

    import src.services.sessions as sessions_mod

    real_time = sessions_mod.time.time
    monkeypatch.setattr(sessions_mod.time, "time", lambda: real_time() + 11)
    a._expire()
    assert a.grant is None
    assert a.requests[pending.request_id].state == "expired"
    # Expiry stops *new* work; the capture in flight survives.
    assert a.session(7) is not None


def test_kill_stops_sessions_and_denies_pending() -> None:
    a = armed()
    from src.services.sessions import Session

    a.add_session(
        Session(
            session_id=9, device_label="d", client_id=1, modes=["audio"], streams=[],
            key=b"k", salt=b"s", created_at=0.0, duration_s=60, byte_budget=1, grant_id="g",
        )
    )
    result = a.kill()
    assert result == {"stopped_sessions": 1, "denied_requests": 0}
    assert a.session(9) is None
    assert a.grant is None
    assert a.snapshot()["state"] == "closed"


def test_kill_requires_rearming() -> None:
    a = armed()
    a.kill()
    with pytest.raises(AdmissionError):
        a.request_session(device_label="d", client_id=1, modes=[audio()], duration_s=60)


def test_empty_grant_is_refused() -> None:
    a = Admission()
    with pytest.raises(AdmissionError):
        a.arm(ttl_s=60, max_sessions=1, byte_budget=1000, allowed_modes=())


# -- registration validation ----------------------------------------------------------

def test_payload_over_the_datagram_budget_is_refused() -> None:
    with pytest.raises(RegistrationError, match="1200|1160|1136"):
        validate_modes([audio(pkt_size=1161)])


def test_echo_enabled_streams_cap_at_1136() -> None:
    validate_modes([audio(pkt_size=1136, echo_policy="all")])
    with pytest.raises(RegistrationError):
        validate_modes([audio(pkt_size=1137, echo_policy="all")])
    # Without echo the extra 24 bytes are available.
    validate_modes([audio(pkt_size=1160, echo_policy="none")])


def test_media_rate_cap_is_50_hz_but_burst_modes_get_200() -> None:
    with pytest.raises(RegistrationError, match="50 Hz"):
        validate_modes([audio(rate_hz=60)])
    validate_modes([audio(name="video", rate_hz=200, pkt_size=1136)])


def test_unknown_family_is_refused() -> None:
    with pytest.raises(RegistrationError, match="unknown families"):
        validate_modes([audio(families=("v4", "v9"))])


# -- streams and keys -----------------------------------------------------------------

def test_stream_ids_are_allocated_with_a_spare_per_mode() -> None:
    plans = allocate_streams([audio(), ModeRequest(name="video")])
    ids = [p.stream_id for p in plans]
    assert ids == [1, 2, 3, 4]
    assert sum(1 for p in plans if p.is_spare) == 2
    assert [p.name for p in plans if not p.is_spare] == ["audio", "video"]


def test_non_udp_modes_get_no_stream() -> None:
    plans = allocate_streams([ModeRequest(name="control"), ModeRequest(name="ws")])
    assert plans == []


def test_hkdf_is_deterministic_and_salt_dependent() -> None:
    master = b"m" * 32
    a = derive_session_key(master, b"1" * 16, 42)
    b = derive_session_key(master, b"1" * 16, 42)
    c = derive_session_key(master, b"2" * 16, 42)
    d = derive_session_key(master, b"1" * 16, 43)
    assert a == b
    assert a != c and a != d
    assert len(a) == 32


def test_hkdf_matches_rfc5869_test_case_1() -> None:
    """If the KDF drifts, every session key silently changes; pin it to the RFC vector."""
    ikm = bytes.fromhex("0b" * 22)
    salt = bytes.fromhex("000102030405060708090a0b0c")
    info = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9")
    okm = hkdf_sha256(ikm, salt, info, length=42)
    assert okm.hex() == (
        "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
        "34007208d5b887185865"
    )


# -- evidence retention ---------------------------------------------------------------

def test_forgetting_a_session_flushes_its_pending_ring_samples() -> None:
    """`kill` stops traffic; it must not destroy measurements that already arrived (plan §4.8)."""
    from src.analysis.counters import BucketCounter
    from src.udp.rings import RingSet, Sample
    from src.udp.receiver import Ingest

    class Writer:
        def __init__(self):
            self.rows = []

        def submit(self, sql, params):
            self.rows.append(params)

    rings = RingSet()
    counters = BucketCounter(writer=Writer())

    class Service:
        def session(self, _sid):  # pragma: no cover - not reached in this test
            return None

    ingest = Ingest(
        service=Service(), rings=rings, pins=None, counters=counters, state=None, ledger=None
    )
    for seq in range(5):
        rings.append(
            7, 1, "v4",
            Sample(seq=seq, rx_rt_ns=1_700_000_000_000_000_000, rx_mono_ns=0, send_ts_ns=0,
                   size=200, flags=0, nonce=0, msg_type=1),
        )
    assert rings.depth() == 5

    ingest.forget_session(7)

    assert rings.depth() == 0, "the ring is emptied"
    assert counters.pending()["pending_rx"] == 5, "but its samples are counted first"
