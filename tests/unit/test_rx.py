"""The instrument's own drop accounting.

These tests pin the two places where a measurement tool most often lies to itself:

* ``SO_RXQ_OVFL`` is **cumulative**, so treating it as a boolean or as a per-packet flag either
  invents drops or hides them permanently.
* a missing counter on a platform without it is **unknown**, not zero.
"""

from __future__ import annotations

import struct
import sys

import pytest

from src.udp.rx import (
    IS_LINUX,
    SCM_TIMESTAMPING,
    SCM_TIMESTAMPNS,
    CumulativeCounter,
    parse_ancillary,
)


def cmsg_timespec(sec: int, nsec: int) -> bytes:
    return struct.pack("<qq", sec, nsec) + b"\x00" * 32


def test_scm_timestamping_yields_realtime_ns() -> None:
    import socket

    anc = [(socket.SOL_SOCKET, SCM_TIMESTAMPING, cmsg_timespec(1_700_000_000, 250_000_000))]
    rx_ns, drops = parse_ancillary(anc)
    assert rx_ns == 1_700_000_000_250_000_000
    assert drops is None


def test_scm_timestampns_is_accepted_as_a_fallback() -> None:
    import socket

    anc = [(socket.SOL_SOCKET, SCM_TIMESTAMPNS, struct.pack("<qq", 5, 6))]
    rx_ns, _ = parse_ancillary(anc)
    assert rx_ns == 5_000_000_006


def test_rxq_ovfl_cmsg_is_read_as_a_uint32() -> None:
    import socket

    from src.udp.rx import SO_RXQ_OVFL

    anc = [(socket.SOL_SOCKET, SO_RXQ_OVFL, struct.pack("<I", 7))]
    rx_ns, drops = parse_ancillary(anc)
    assert drops == 7
    assert rx_ns is None


def test_unknown_and_foreign_cmsgs_are_ignored() -> None:
    assert parse_ancillary([]) == (None, None)
    assert parse_ancillary([(6, 99, b"junk"), (1, SCM_TIMESTAMPING, b"short")]) == (None, None)


def test_zero_timestamp_is_not_reported_as_epoch() -> None:
    """A disabled timestamp arrives as zeros; reporting 1970 as an arrival time would be a bug."""
    import socket

    rx_ns, _ = parse_ancillary([(socket.SOL_SOCKET, SCM_TIMESTAMPING, cmsg_timespec(0, 0))])
    assert rx_ns is None


# -- cumulative counter ----------------------------------------------------------------

def test_first_observation_is_the_baseline_and_reports_no_drop() -> None:
    c = CumulativeCounter()
    assert c.observe(100) == 0
    assert c.since_baseline == 0


def test_delta_is_relative_to_the_previous_observation() -> None:
    c = CumulativeCounter()
    c.observe(100)
    assert c.observe(103) == 3
    assert c.observe(103) == 0
    assert c.observe(110) == 7
    assert c.since_baseline == 10


def test_a_wrap_is_a_wrap_not_a_negative_rate() -> None:
    c = CumulativeCounter()
    c.observe(0xFFFFFFFE)
    assert c.observe(1) == 3          # 0xFFFFFFFE -> 0xFFFFFFFF -> 0 -> 1
    assert c.since_baseline == 3


def test_a_counter_reset_is_treated_as_wrap_not_as_a_huge_drop() -> None:
    """A socket recreated (or a counter reset) must not report 4 billion phantom drops."""
    c = CumulativeCounter()
    c.observe(1000)
    delta = c.observe(1)
    assert delta <= 0xFFFFFFFF
    assert delta < 2000


@pytest.mark.skipif(not IS_LINUX, reason="Linux-only receive instrumentation")
def test_linux_exposes_the_kernel_options() -> None:
    from src.udp.rx import SO_RXQ_OVFL, SO_TIMESTAMPING

    assert SO_RXQ_OVFL is not None
    assert SO_TIMESTAMPING is not None


@pytest.mark.skipif(IS_LINUX, reason="documents the honest degradation on other platforms")
def test_non_linux_reports_unknown_not_zero() -> None:
    assert sys.platform != "linux"
    # Nothing to assert about the socket here: the point is that RxSocket.rxq_available is False and
    # the integrity gate must treat that as unknown. Covered in test_receiver.py.


# -- /proc/net/udp cross-check ---------------------------------------------------------

FAKE_PROC = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  1234: 00000000:1F90 00000000:0000 07 00000000:00000000 00:00000000 00000000  1001        0 12345 2 0000000000000000 0
  5678: 0100007F:1F90 00000000:0000 07 00000000:00000010 00:00000000 00000000  1001        0 12346 2 0000000000000000 17
  9999: 00000000:0050 00000000:0000 07 00000000:00000000 00:00000000 00000000  1001        0 12347 2 0000000000000000 99
"""


def test_proc_net_udp_matches_on_the_local_port(tmp_path) -> None:
    from src.udp.rx import read_proc_net_udp

    path = tmp_path / "udp"
    path.write_text(FAKE_PROC, encoding="ascii")
    rows = read_proc_net_udp(8080, path=str(path))     # 0x1F90 == 8080
    assert len(rows) == 2
    # /proc/net/udp prints the drop counter in hex: 0x17 is 23.
    assert {row["drops"] for row in rows} == {0, 0x17}
    assert any(row["rx_queue"] == 0x10 for row in rows)


def test_proc_net_udp_is_silent_when_unavailable() -> None:
    from src.udp.rx import read_proc_net_udp

    assert read_proc_net_udp(8080, path="/nonexistent/proc/net/udp") == []
