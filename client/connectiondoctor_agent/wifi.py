"""Wi-Fi telemetry: what the local radio was doing while the measurement ran.

This is the one measurement that can separate two very different findings that look identical from the
server's side:

* the **path** went quiet, and the radio was healthy the whole time;
* the **access point** dropped us, and the path was never given a chance.

Without it, a verdict that says "Wi-Fi plus path" cannot weigh the two, and the owner is left guessing.

Three rules, each of which is the difference between data and noise:

1. **Unavailable is `None`, never zero.** A desktop with no radio, or a parser that does not recognise
   the output, reports "unobserved" with a reason. `signal_percent = 0` would read as "the Wi-Fi died",
   which is exactly the wrong conclusion to manufacture.
2. **Percent is not dBm.** Windows reports a 0-100 quality figure, Linux a dBm level; they are not
   interchangeable and are never converted into each other by guesswork.
3. **Parsing is separated from collection**, so the parsers can be tested against real output without
   running any command.

Windows uses `netsh wlan show interfaces`; Linux prefers `iw dev <iface> link` and falls back to
`/proc/net/wireless`; macOS uses `airport -I` where it still exists.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class WifiSample:
    available: bool
    source: str = ""
    interface: str | None = None
    ssid: str | None = None
    state: str | None = None
    signal_percent: int | None = None
    signal_dbm: int | None = None
    rx_rate_mbps: float | None = None
    tx_rate_mbps: float | None = None
    channel: str | None = None
    reason: str = ""
    raw_keys: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "source": self.source,
            "interface": self.interface,
            "ssid": self.ssid,
            "state": self.state,
            "signal_percent": self.signal_percent,
            "signal_dbm": self.signal_dbm,
            "rx_rate_mbps": self.rx_rate_mbps,
            "tx_rate_mbps": self.tx_rate_mbps,
            "channel": self.channel,
            "reason": self.reason,
            "raw_keys": list(self.raw_keys),
        }

    def line(self) -> str:
        if not self.available:
            return f"wi-fi: unobserved ({self.reason or 'no radio reported'})"
        parts = [f"wi-fi {self.ssid or 'unknown SSID'}"]
        if self.signal_percent is not None:
            parts.append(f"signal {self.signal_percent}%")
        if self.signal_dbm is not None:
            parts.append(f"signal {self.signal_dbm} dBm")
        if self.tx_rate_mbps is not None:
            parts.append(f"tx {self.tx_rate_mbps:g} Mbps")
        return ", ".join(parts)


def unavailable(reason: str, *, source: str = "") -> WifiSample:
    return WifiSample(available=False, source=source, reason=reason)


# ---------------------------------------------------------------------------------------
# Parsers (pure: no subprocess, no platform checks)
# ---------------------------------------------------------------------------------------

def parse_netsh(text: str) -> WifiSample:
    """`netsh wlan show interfaces` on Windows.

    Output is localised, so fields are matched on the value shape (percent, Mbps) rather than on the
    English label alone: a German or Japanese Windows must not silently yield "unavailable".
    """
    if not text.strip():
        return unavailable("netsh returned nothing", source="netsh")
    # Windows will not reveal WLAN details unless Location services is on, and some queries need
    # elevation. That is a privacy/permission decision, not a network state -- reporting it as
    # "no wireless connection" would be a lie, and asking for elevation would be worse.
    lowered_text = text.lower()
    if "location permission" in lowered_text or "privacy-location" in lowered_text:
        return unavailable(
            "Windows requires Location services permission to expose WLAN details; the measurement "
            "still works without it, but the radio cannot be reported",
            source="netsh",
        )
    if "requires elevation" in lowered_text or "error 5" in lowered_text:
        return unavailable(
            "Windows refused the WLAN query without elevation; the agent will not ask for admin "
            "rights to read a radio",
            source="netsh",
        )
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key.strip().lower()] = value.strip()
    if not fields:
        return unavailable("netsh output not recognised", source="netsh")

    sample = WifiSample(available=True, source="netsh", raw_keys=sorted(fields))
    for key, value in fields.items():
        lowered = key.lower()
        if lowered in ("name", "ssid") and value:
            if lowered == "name":
                sample.interface = sample.interface or value
            else:
                sample.ssid = value
        elif "state" in lowered or "status" in lowered:
            sample.state = sample.state or value
        elif "%" in value and sample.signal_percent is None:
            match = re.search(r"(\d+)\s*%", value)
            if match:
                sample.signal_percent = int(match.group(1))
        elif "mbps" in lowered or "rate" in lowered:
            # The unit lives in the LABEL ("Receive rate (Mbps)"), the number in the value.
            match = re.search(r"([\d.,]+)", value)
            if match:
                rate = float(match.group(1).replace(",", "."))
                if "receive" in lowered or "rx" in lowered:
                    sample.rx_rate_mbps = rate
                elif "transmit" in lowered or "tx" in lowered:
                    sample.tx_rate_mbps = rate
                elif sample.rx_rate_mbps is None:
                    sample.rx_rate_mbps = rate
                else:
                    sample.tx_rate_mbps = rate
        elif "channel" in lowered or "kanal" in lowered:
            sample.channel = value
    if sample.ssid is None and sample.signal_percent is None:
        return unavailable("netsh reported no SSID or signal: not a wireless connection",
                           source="netsh")
    return sample


def parse_iw(text: str) -> WifiSample:
    """`iw dev <iface> link` on Linux: dBm, which is NOT a percentage."""
    if not text.strip():
        return unavailable("iw returned nothing", source="iw")
    if "Not connected" in text:
        return WifiSample(available=True, source="iw", state="not connected")
    sample = WifiSample(available=True, source="iw")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Connected to"):
            sample.state = "connected"
        elif stripped.startswith("SSID:"):
            sample.ssid = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("signal:"):
            match = re.search(r"(-?\d+)\s*dBm", stripped)
            if match:
                sample.signal_dbm = int(match.group(1))
        elif stripped.startswith("freq:"):
            sample.channel = stripped.split(":", 1)[1].strip()
        elif "bitrate" in stripped.lower():
            match = re.search(r"([\d.]+)\s*MBit/s", stripped)
            if match:
                sample.tx_rate_mbps = float(match.group(1))
    if sample.ssid is None and sample.signal_dbm is None:
        return unavailable("iw reported no SSID or signal", source="iw")
    return sample


def parse_proc_wireless(text: str) -> WifiSample:
    """`/proc/net/wireless`: link quality and level, in the kernel's own units."""
    lines = [line for line in text.splitlines() if ":" in line and "|" not in line]
    for line in lines:
        iface, rest = line.split(":", 1)
        values = [part.strip().rstrip(".") for part in rest.split()]
        if len(values) < 3:
            continue
        try:
            quality = int(float(values[1]))
            level = int(float(values[2]))
        except ValueError:
            continue
        return WifiSample(
            available=True,
            source="/proc/net/wireless",
            interface=iface.strip(),
            signal_percent=quality if 0 <= quality <= 100 else None,
            signal_dbm=level if level < 0 else None,
        )
    return unavailable("/proc/net/wireless had no usable interface", source="/proc/net/wireless")


def parse_airport(text: str) -> WifiSample:
    """`airport -I` on macOS. Kept because it is the only stable text interface on older systems."""
    if not text.strip():
        return unavailable("airport returned nothing", source="airport")
    sample = WifiSample(available=True, source="airport")
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if key == "SSID":
            sample.ssid = value
        elif key == "state":
            sample.state = value
        elif key == "agrCtlRSSI":
            try:
                sample.signal_dbm = int(value)
            except ValueError:
                pass
        elif key == "lastTxRate":
            try:
                sample.tx_rate_mbps = float(value)
            except ValueError:
                pass
        elif key == "channel":
            sample.channel = value
    if sample.ssid is None and sample.signal_dbm is None and sample.state is None:
        return unavailable("airport output not recognised", source="airport")
    return sample


# ---------------------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------------------

def _run(command: list[str], timeout: float = 4.0) -> str | None:
    if shutil.which(command[0]) is None:
        return None
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if result.returncode != 0 and not result.stdout:
        return None
    return result.stdout


def collect() -> WifiSample:
    """Sample the radio once. Never raises: an unobserved radio is a valid answer."""
    try:
        if sys.platform == "win32":
            text = _run(["netsh", "wlan", "show", "interfaces"])
            if text is None:
                return unavailable("netsh unavailable", source="netsh")
            return parse_netsh(text)

        if sys.platform == "darwin":
            text = _run(["airport", "-I"])
            if text is None:
                return unavailable("airport unavailable (removed in newer macOS)", source="airport")
            return parse_airport(text)

        # Linux: prefer iw (dBm), fall back to the kernel file.
        interfaces = [
            name for name in _list_linux_interfaces()
        ]
        for iface in interfaces:
            text = _run(["iw", "dev", iface, "link"])
            if text:
                sample = parse_iw(text)
                if sample.available:
                    sample.interface = sample.interface or iface
                    return sample
        try:
            with open("/proc/net/wireless", encoding="utf-8") as handle:
                return parse_proc_wireless(handle.read())
        except OSError:
            return unavailable("no wireless interface found", source="/proc/net/wireless")
    except Exception as exc:  # pragma: no cover - defensive
        return unavailable(f"wi-fi telemetry failed: {exc}")


def _list_linux_interfaces() -> list[str]:
    try:
        with open("/proc/net/wireless", encoding="utf-8") as handle:
            return [
                line.split(":", 1)[0].strip()
                for line in handle
                if ":" in line and "|" not in line
            ]
    except OSError:
        return []
