"""Wi-Fi telemetry: parsers tested against real output shapes, absence tested as absence.

The failure this guards against is manufacturing a conclusion: a parser that returns 0 % for output it
did not recognise would read as "the Wi-Fi died", which is one of the two things this module exists to
distinguish.
"""

from __future__ import annotations

import pytest

from client.connectiondoctor_agent.wifi import (
    collect,
    parse_airport,
    parse_iw,
    parse_netsh,
    parse_proc_wireless,
    unavailable,
)

NETSH_EN = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wi-Fi 6 AX201 160MHz
    GUID                   : 1234abcd
    State                  : connected
    SSID                   : home-9d3
    BSSID                  : 00:11:22:33:44:55
    Signal                 : 78%
    Receive rate (Mbps)    : 866.7
    Transmit rate (Mbps)   : 866.7
    Channel                : 44
"""

NETSH_DE = """
    Name                   : WLAN
    Status                 : verbunden
    SSID                   : home-9d3
    Signal                 : 61%
    Uebertragungsrate (Mbps) : 300
"""

IW_LINK = """Connected to 00:11:22:33:44:55 (on wlp2s0)
\tSSID: home-9d3
\tfreq: 5220
\tsignal: -52 dBm
\ttx bitrate: 780.0 MBit/s
"""

IW_DISCONNECTED = "Not connected.\n"

PROC_WIRELESS = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlp2s0: 0000   62.  -48.  -256        0      0      0      3      0        0
"""

AIRPORT = """     agrCtlRSSI: -55
     agrCtlNoise: -90
            state: running
          lastTxRate: 867
             channel: 44,80
              SSID: home-9d3
"""


# ---------------------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------------------

def test_netsh_english_is_parsed() -> None:
    sample = parse_netsh(NETSH_EN)
    assert sample.available is True
    assert sample.ssid == "home-9d3"
    assert sample.signal_percent == 78
    assert sample.state == "connected"
    assert sample.channel == "44"
    assert sample.tx_rate_mbps is not None


def test_netsh_in_another_language_is_still_parsed() -> None:
    """Windows localises the labels; matching only English would silently report 'no radio'."""
    sample = parse_netsh(NETSH_DE)
    assert sample.available is True
    assert sample.ssid == "home-9d3"
    assert sample.signal_percent == 61


def test_netsh_garbage_is_unobserved_not_zero_signal() -> None:
    sample = parse_netsh("something entirely unexpected")
    assert sample.available is False
    assert sample.signal_percent is None, "0 % would read as 'the Wi-Fi died'"


def test_iw_reports_dbm_not_a_percentage() -> None:
    sample = parse_iw(IW_LINK)
    assert sample.available is True
    assert sample.ssid == "home-9d3"
    assert sample.signal_dbm == -52
    assert sample.signal_percent is None, "dBm and percent are not interchangeable"
    assert sample.tx_rate_mbps == pytest.approx(780.0)


def test_iw_not_connected_is_a_state_not_a_failure() -> None:
    sample = parse_iw(IW_DISCONNECTED)
    assert sample.available is True
    assert sample.state == "not connected"


def test_proc_wireless_gives_quality_and_level_separately() -> None:
    sample = parse_proc_wireless(PROC_WIRELESS)
    assert sample.available is True
    assert sample.interface == "wlp2s0"
    assert sample.signal_percent == 62
    assert sample.signal_dbm == -48


def test_airport_is_parsed() -> None:
    sample = parse_airport(AIRPORT)
    assert sample.available is True
    assert sample.ssid == "home-9d3"
    assert sample.signal_dbm == -55
    assert sample.state == "running"


# ---------------------------------------------------------------------------------------
# Absence
# ---------------------------------------------------------------------------------------

def test_absence_always_carries_a_reason() -> None:
    sample = unavailable("no radio on this machine")
    assert sample.available is False
    assert sample.reason
    assert "unobserved" in sample.line()


def test_an_unavailable_sample_never_reports_zero_signal() -> None:
    sample = unavailable("desktop with no wireless interface")
    payload = sample.as_dict()
    assert payload["signal_percent"] is None
    assert payload["signal_dbm"] is None
    assert payload["available"] is False


def test_the_sample_serialises_for_the_verdict() -> None:
    payload = parse_netsh(NETSH_EN).as_dict()
    for key in ("available", "source", "ssid", "signal_percent", "reason"):
        assert key in payload


def test_collect_never_raises_on_this_machine() -> None:
    """Whatever this platform is, collect() returns a sample rather than an exception."""
    sample = collect()
    assert isinstance(sample.available, bool)
    if not sample.available:
        assert sample.reason, "an unobserved radio must say why"


def test_windows_location_permission_is_reported_as_a_permission_not_a_network_state() -> None:
    """Real output from this machine: Windows hides WLAN details without Location services.

    Reporting that as "no wireless connection" would be a lie, and demanding elevation to read a
    radio would be worse.
    """
    text = (
        "\r\nThere are 2 interfaces on the system: \r\n"
        "Network shell commands need location permission to access WLAN information. "
        "Turn on Location services on the Location page in Privacy & security settings.\r\n"
    )
    sample = parse_netsh(text)
    assert sample.available is False
    assert "Location services" in sample.reason
    assert "still works" in sample.reason
    assert sample.signal_percent is None


def test_a_windows_elevation_refusal_is_not_a_network_state() -> None:
    text = "Function WlanQueryInterface returns error 5:\nThe requested operation requires elevation"
    sample = parse_netsh(text)
    assert sample.available is False
    assert "elevation" in sample.reason


def test_both_rates_are_parsed_from_their_labels() -> None:
    sample = parse_netsh(NETSH_EN)
    assert sample.rx_rate_mbps == pytest.approx(866.7)
    assert sample.tx_rate_mbps == pytest.approx(866.7)
