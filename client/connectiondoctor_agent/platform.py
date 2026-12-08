"""Platform behaviour that changes a measurement, made explicit and reported.

Three things here can silently corrupt a reading if they are assumed rather than requested:

* **Sleep.** A laptop that suspends produces server-side silence indistinguishable from a dead path.
  `keep_awake()` asks the OS not to sleep and *reports whether it was granted* -- an agent that
  believes it is awake while the machine sleeps will file its own suspend as a network fault.
* **Priority.** A sender that loses the CPU looks like a send stall. Raising priority is best-effort
  and its outcome is recorded, so a `client-send-stall` can be read against what was actually asked
  for.
* **The gateway probe.** `attribute()` needs to know whether the break is on this side of the gateway.
  That probe is **TCP**, not ICMP: raw ICMP needs privilege, and the plan's honesty rule is that a
  probe must state what it measured. A TCP connect to the gateway is what this reports, and the name
  says so.

Nothing here raises on failure: each returns a status the verdict can carry. A diagnostic tool that
dies because it could not raise its priority is a tool that produces no evidence.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable


# ---------------------------------------------------------------------------------------
# Keep awake
# ---------------------------------------------------------------------------------------

@dataclass(slots=True)
class AwakeStatus:
    requested: bool
    granted: bool
    mechanism: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "granted": self.granted,
            "mechanism": self.mechanism,
            "detail": self.detail,
        }

    def line(self) -> str:
        if not self.requested:
            return "keep-awake: not requested (the machine may suspend mid-run)"
        if self.granted:
            return f"keep-awake: granted via {self.mechanism}"
        return f"keep-awake: NOT granted ({self.mechanism}): {self.detail}"


class Awake:
    """Context manager that asks the OS to stay awake and reports the outcome."""

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.status = AwakeStatus(requested=enabled, granted=False, mechanism="none")
        self._release: Callable[[], None] | None = None
        self._process: subprocess.Popen | None = None

    def __enter__(self) -> "Awake":
        if not self.enabled:
            return self
        try:
            if sys.platform == "win32":  # pragma: no cover - platform specific
                self._windows()
            elif sys.platform == "darwin":  # pragma: no cover
                self._macos()
            else:  # pragma: no cover
                self._linux()
        except Exception as exc:  # never fail a run because of this
            self.status = AwakeStatus(True, False, self.status.mechanism, str(exc))
        return self

    def __exit__(self, *exc: object) -> None:
        if self._release is not None:
            try:
                self._release()
            except Exception:
                pass
        if self._process is not None:
            try:
                self._process.terminate()
            except Exception:
                pass

    # -- backends --------------------------------------------------------------
    def _windows(self) -> None:  # pragma: no cover - platform specific
        import ctypes

        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        # System only, not the display: turning off a screen is not our business.
        result = kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        if not result:
            self.status = AwakeStatus(True, False, "SetThreadExecutionState", "returned 0")
            return
        self._release = lambda: kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        self.status = AwakeStatus(True, True, "SetThreadExecutionState")

    def _macos(self) -> None:  # pragma: no cover - platform specific
        self._process = subprocess.Popen(
            ["caffeinate", "-i", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.status = AwakeStatus(True, True, "caffeinate -i")

    def _linux(self) -> None:  # pragma: no cover - platform specific
        self._process = subprocess.Popen(
            ["systemd-inhibit", "--what=sleep", "--why=ConnectionDoctor measurement", "sleep", "86400"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.status = AwakeStatus(True, True, "systemd-inhibit --what=sleep")


# ---------------------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------------------

@dataclass(slots=True)
class PriorityStatus:
    requested: bool
    granted: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"requested": self.requested, "granted": self.granted, "detail": self.detail}


def raise_priority(*, enabled: bool = True) -> PriorityStatus:
    """Best-effort: a sender that loses the CPU looks like a send stall, so say what was asked."""
    if not enabled:
        return PriorityStatus(False, False, "not requested")
    try:
        if sys.platform == "win32":  # pragma: no cover
            import ctypes

            THREAD_PRIORITY_ABOVE_NORMAL = 1
            handle = ctypes.windll.kernel32.GetCurrentThread()  # type: ignore[attr-defined]
            ok = ctypes.windll.kernel32.SetThreadPriority(handle, THREAD_PRIORITY_ABOVE_NORMAL)  # type: ignore[attr-defined]
            return PriorityStatus(True, bool(ok), "SetThreadPriority(ABOVE_NORMAL)")
        nice = os.nice(-5)  # type: ignore[attr-defined]
        return PriorityStatus(True, True, f"nice -> {nice}")
    except Exception as exc:  # pragma: no cover
        return PriorityStatus(True, False, str(exc))


# ---------------------------------------------------------------------------------------
# Gateway probe
# ---------------------------------------------------------------------------------------

@dataclass(slots=True)
class GatewayProbe:
    host: str
    port: int
    reachable: bool | None
    elapsed_ms: float | None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "reachable": self.reachable,
            "elapsed_ms": self.elapsed_ms,
            "detail": self.detail,
            "protocol": "tcp",
        }


def probe_gateway(
    host: str,
    *,
    ports: tuple[int, ...] = (443, 80, 53),
    timeout: float = 1.5,
    connect: Callable[[tuple[str, int], float], bool] | None = None,
) -> GatewayProbe:
    """TCP reachability of the gateway, so axis B can say 'this side' or 'past it'.

    `reachable is None` means unobserved -- never False. A probe that could not run must not read as
    "the gateway is down", because that is exactly the misdiagnosis that sends someone to reboot a
    router that was never the problem.
    """
    if not host:
        return GatewayProbe(host, 0, None, None, "no gateway address was supplied")

    def default_connect(address: tuple[str, int], limit: float) -> bool:
        family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(limit)
            return sock.connect_ex(address) == 0

    attempt = connect or default_connect
    last_detail = ""
    for port in ports:
        started = time.monotonic()
        try:
            if attempt((host, port), timeout):
                return GatewayProbe(host, port, True, round((time.monotonic() - started) * 1000, 2))
            last_detail = f"tcp {host}:{port} refused or filtered"
        except OSError as exc:
            last_detail = f"tcp {host}:{port}: {exc}"
    if not last_detail:
        return GatewayProbe(host, 0, None, None, "no port was probed")
    return GatewayProbe(host, 0, False, None, last_detail)


def gateway_address() -> str | None:
    """The default gateway, from the OS. `None` when it cannot be read -- never a guess."""
    try:
        if sys.platform == "win32":  # pragma: no cover
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                if "Default Gateway" in line and ":" in line:
                    value = line.split(":", 1)[1].strip()
                    if value and value != "":
                        return value
            return None
        if sys.platform == "darwin":  # pragma: no cover
            out = subprocess.run(["route", "-n", "get", "default"], capture_output=True,
                                 text=True, timeout=5).stdout
            for line in out.splitlines():
                if "gateway:" in line:
                    return line.split(":", 1)[1].strip() or None
            return None
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True,
                             text=True, timeout=5).stdout  # pragma: no cover
        parts = out.split()
        if "via" in parts:
            return parts[parts.index("via") + 1]
    except Exception:
        return None
    return None
