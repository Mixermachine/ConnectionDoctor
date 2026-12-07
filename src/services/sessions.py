"""Sessions: HKDF keys, stream allocation, and the fail-closed admission state machine.

Admission (plan §4.8) answers a different question from authentication. Auth says *who*; admission
says *whether, now, for what*. The server boots ``closed`` and stays closed until an operator arms a
grant, because a diagnostic endpoint that will stream at 50 Hz for anyone with a token is a liability.

Design points that the tests pin:

* A grant lives in memory only. A restart boots ``closed`` — resuming a persisted capture is not the
  same as accepting new traffic.
* ``load`` and ``mapping`` never auto-approve, whatever the grant says.
* A mode outside ``allowed_modes`` is an immediate ``403 mode_not_granted``, never a request that
  pends forever.
* Requests expire after 60 s, carrying the device label, modes, rates and projected volume so
  approval is informed.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Sequence

from config.settings import (
    NEVER_AUTO_APPROVE,
    UDP_MODES,
    mode_bytes_per_s,
    project_session_bytes,
)

log = logging.getLogger("connectiondoctor.sessions")

SALT_LEN = 16
REQUEST_TTL_S = 60.0
CODE_DIGITS = 6


# --------------------------------------------------------------------------------------
# HKDF-SHA256 (RFC 5869) — implemented here so the server has no crypto dependency beyond hmac.
# --------------------------------------------------------------------------------------

def hkdf_sha256(master: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    if not master:
        raise ValueError("master key must not be empty")
    prk = hmac.new(salt or b"\x00" * 32, master, hashlib.sha256).digest()
    okm = b""
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


def derive_session_key(master: bytes, salt: bytes, session_id: int) -> bytes:
    return hkdf_sha256(master, salt, str(session_id).encode("ascii"), 32)


# --------------------------------------------------------------------------------------
# Modes and streams
# --------------------------------------------------------------------------------------

@dataclass(slots=True)
class ModeRequest:
    """One mode as requested by a client.

    ``pkt_size`` is the **payload** length. The datagram is 40 B larger, plus the 24 B echo trailer
    when echo is enabled — so the echo-safe ceiling is 1136 B, not 1200 B. Being explicit here
    prevents the classic off-by-64 that silently fragments a datagram on the path under test.
    """

    name: str
    families: tuple[str, ...] = ("v4", "v6")
    rate_hz: float | None = None
    bitrate: int | None = None
    pkt_size: int = 160
    echo_policy: str | None = None
    duration_s: int | None = None

    def normalised(self) -> "ModeRequest":
        from config.settings import default_echo_policy

        rate = self.rate_hz
        if rate is None:
            rate = 1.0 if self.name in ("soak", "control") else 50.0
        return ModeRequest(
            name=self.name,
            families=tuple(sorted(set(self.families))),
            rate_hz=float(rate),
            bitrate=self.bitrate,
            pkt_size=int(self.pkt_size),
            echo_policy=self.echo_policy or default_echo_policy(self.name),
            duration_s=self.duration_s,
        )

    def projection_bytes(self, duration_s: int) -> int:
        echo = (self.echo_policy or "") != "none"
        return int(
            mode_bytes_per_s(self.name, families=len(self.families), echo=echo) * duration_s
        )


@dataclass(slots=True)
class StreamPlan:
    stream_id: int
    name: str
    families: tuple[str, ...]
    rate_hz: float
    pkt_size: int
    echo_policy: str
    is_spare: bool = False


@dataclass(slots=True)
class Session:
    session_id: int
    device_label: str
    client_id: int | None
    modes: list[str]
    streams: list[StreamPlan]
    key: bytes
    salt: bytes
    created_at: float
    duration_s: int
    byte_budget: int
    grant_id: str | None
    state: str = "active"
    bytes_estimate: int = 0
    # Per-stream pps budget, filled at registration.
    pps_budget: dict[int, float] = field(default_factory=dict)

    @property
    def expires_at(self) -> float:
        return self.created_at + self.duration_s


class AdmissionState(str, Enum):
    CLOSED = "closed"
    ARMED = "armed"


class AdmissionError(RuntimeError):
    def __init__(self, message: str, *, status: int = 400, code: str = "admission_error"):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(slots=True)
class Grant:
    grant_id: str
    ttl_s: int
    max_sessions: int
    byte_budget: int
    allowed_modes: tuple[str, ...]
    allowed_devices: tuple[str, ...]
    allow_soak: bool = False
    created_at: float = field(default_factory=time.time)
    created_by: str = "operator"

    @property
    def expires_at(self) -> float:
        return self.created_at + self.ttl_s

    def expired(self, now: float | None = None) -> bool:
        return (now or time.time()) >= self.expires_at

    def as_dict(self) -> dict[str, Any]:
        remaining = max(0.0, self.expires_at - time.time())
        return {
            "grant_id": self.grant_id,
            "ttl_s": self.ttl_s,
            "remaining_s": round(remaining, 1),
            "max_sessions": self.max_sessions,
            "byte_budget": self.byte_budget,
            "allowed_modes": list(self.allowed_modes),
            "allowed_devices": list(self.allowed_devices),
            "allow_soak": self.allow_soak,
            "created_by": self.created_by,
        }


@dataclass(slots=True)
class PendingRequest:
    request_id: str
    request_code: str
    device_label: str
    client_id: int | None
    modes: list[ModeRequest]
    src_ip: str | None
    duration_s: int
    created_at: float = field(default_factory=time.time)
    bytes_estimate: int = 0
    session_id: int | None = None
    state: str = "pending"  # pending | approved | denied | expired
    reason: str | None = None

    @property
    def expired(self) -> bool:
        return self.state == "pending" and (time.time() - self.created_at) > REQUEST_TTL_S

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "request_code": self.request_code,
            "device_label": self.device_label,
            "modes": [m.name for m in self.modes],
            "families": sorted({f for m in self.modes for f in m.families}),
            "rates": {m.name: m.rate_hz for m in self.modes},
            "src_ip": self.src_ip,
            "duration_s": self.duration_s,
            "bytes_estimate": self.bytes_estimate,
            "state": self.state,
            "reason": self.reason,
            "age_s": round(time.time() - self.created_at, 1),
            "expires_in_s": round(max(0.0, REQUEST_TTL_S - (time.time() - self.created_at)), 1),
            "session_id": self.session_id,
        }


class Admission:
    """The fail-closed admission state machine. Process-lifetime state only."""

    def __init__(self, *, max_sessions_global: int = 16) -> None:
        self.state = AdmissionState.CLOSED
        self.grant: Grant | None = None
        self.requests: dict[str, PendingRequest] = {}
        self.sessions: dict[int, Session] = {}
        self.killed_at: float | None = None
        self.max_sessions_global = max_sessions_global

    # -- state -----------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        self._expire()
        return {
            "state": self.state.value,
            "grant": self.grant.as_dict() if self.grant else None,
            "active_sessions": len(self.sessions),
            "pending_requests": sum(1 for r in self.requests.values() if r.state == "pending"),
            "killed": self.killed_at is not None,
        }

    @property
    def armed(self) -> bool:
        self._expire()
        return self.state is AdmissionState.ARMED

    def _expire(self) -> None:
        now = time.time()
        if self.grant and self.grant.expired(now):
            log.info("grant %s expired", self.grant.grant_id)
            self.grant = None
            # Expiry denies pending work; it never truncates a running capture (plan §4.8).
            for req in self.requests.values():
                if req.state == "pending":
                    req.state = "expired"
                    req.reason = "grant expired"
            if not self.sessions:
                self.state = AdmissionState.CLOSED
        for req in self.requests.values():
            if req.expired:
                req.state = "expired"
                req.reason = "not approved within 60 s"

    # -- operator actions ------------------------------------------------------
    def arm(
        self,
        *,
        ttl_s: int,
        max_sessions: int,
        byte_budget: int,
        allowed_modes: Sequence[str],
        allowed_devices: Sequence[str] = (),
        allow_soak: bool = False,
        created_by: str = "operator",
    ) -> Grant:
        if ttl_s <= 0:
            raise AdmissionError("ttl_s must be positive")
        if max_sessions <= 0:
            raise AdmissionError("max_sessions must be positive")
        if not allowed_modes:
            raise AdmissionError("allowed_modes must not be empty")
        self.grant = Grant(
            grant_id=secrets.token_hex(6),
            ttl_s=int(ttl_s),
            max_sessions=int(max_sessions),
            byte_budget=int(byte_budget),
            allowed_modes=tuple(sorted(set(allowed_modes))),
            allowed_devices=tuple(sorted(set(allowed_devices))),
            allow_soak=bool(allow_soak),
            created_by=created_by,
        )
        self.state = AdmissionState.ARMED
        self.killed_at = None
        log.info(
            "armed grant %s: ttl=%ss modes=%s devices=%s",
            self.grant.grant_id,
            ttl_s,
            ",".join(self.grant.allowed_modes),
            ",".join(self.grant.allowed_devices) or "*",
        )
        return self.grant

    def disarm(self) -> None:
        """Return to closed without destroying evidence. Pending work is denied."""
        self.grant = None
        self.state = AdmissionState.CLOSED
        for req in self.requests.values():
            if req.state == "pending":
                req.state = "denied"
                req.reason = "server disarmed"

    def kill(self) -> dict[str, int]:
        """Stop all traffic. Measurement rows and audit history are retained (plan §4.8)."""
        stopped = len(self.sessions)
        self.sessions.clear()
        pending = 0
        for req in self.requests.values():
            if req.state == "pending":
                req.state = "denied"
                req.reason = "kill switch"
                pending += 1
        self.grant = None
        self.state = AdmissionState.CLOSED
        self.killed_at = time.time()
        log.warning("kill switch: stopped %d session(s), denied %d request(s)", stopped, pending)
        return {"stopped_sessions": stopped, "denied_requests": pending}

    # -- client requests -------------------------------------------------------
    def request_session(
        self,
        *,
        device_label: str,
        client_id: int | None,
        modes: Iterable[ModeRequest],
        duration_s: int,
        src_ip: str | None = None,
        max_duration_s: int = 6 * 3600,
        max_duration_soak_s: int = 25 * 3600,
    ) -> PendingRequest:
        self._expire()
        if self.state is not AdmissionState.ARMED or self.grant is None:
            raise AdmissionError(
                "server is closed: no grant is active", status=503, code="closed"
            )
        grant = self.grant

        requested = [m.normalised() for m in modes]
        if not requested:
            raise AdmissionError("at least one mode is required")
        names = sorted({m.name for m in requested})

        outside = [n for n in names if n not in grant.allowed_modes]
        if outside:
            raise AdmissionError(
                f"mode_not_granted: {', '.join(outside)}", status=403, code="mode_not_granted"
            )
        if grant.allowed_devices and device_label not in grant.allowed_devices:
            raise AdmissionError(
                "device_not_granted: this device is not in the grant's allowed_devices",
                status=403,
                code="device_not_granted",
            )

        cap = max_duration_soak_s if ("soak" in names and grant.allow_soak) else max_duration_s
        duration_s = max(1, min(int(duration_s), cap))

        if len(self.sessions) >= grant.max_sessions:
            raise AdmissionError(
                f"grant session limit reached ({grant.max_sessions})",
                status=429,
                code="session_limit",
            )
        if len(self.sessions) >= self.max_sessions_global:
            raise AdmissionError(
                "server session limit reached", status=429, code="session_limit"
            )

        estimate = project_session_bytes(names, duration_s, families=2)
        if estimate > grant.byte_budget:
            raise AdmissionError(
                f"projected {estimate} B exceeds the grant budget {grant.byte_budget} B",
                status=413,
                code="byte_budget",
            )

        req = PendingRequest(
            request_id=secrets.token_hex(8),
            request_code=f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}",
            device_label=device_label,
            client_id=client_id,
            modes=requested,
            src_ip=src_ip,
            duration_s=duration_s,
            bytes_estimate=estimate,
        )

        needs_approval = bool(set(names) & set(NEVER_AUTO_APPROVE))
        if not needs_approval:
            req.state = "approved"
            req.reason = "auto-approved by grant (no load/mapping mode requested)"
        self.requests[req.request_id] = req
        return req

    def approve(self, request_id: str, *, actor: str = "operator") -> PendingRequest:
        self._expire()
        req = self._request(request_id)
        if req.state == "approved":
            return req
        if req.state != "pending":
            raise AdmissionError(
                f"request is {req.state}", status=409, code="request_not_pending"
            )
        if not self.armed:
            raise AdmissionError("grant expired or closed", status=503, code="closed")
        req.state = "approved"
        req.reason = f"approved by {actor}"
        log.info("approved session request %s (%s)", req.request_id, req.device_label)
        return req

    def deny(self, request_id: str, *, actor: str = "operator", reason: str | None = None):
        req = self._request(request_id)
        if req.state in ("denied", "expired"):
            return req
        if req.state == "approved" and req.session_id is not None:
            raise AdmissionError(
                "session already issued; use kill to stop it", status=409, code="already_issued"
            )
        req.state = "denied"
        req.reason = reason or f"denied by {actor}"
        return req

    def _request(self, request_id: str) -> PendingRequest:
        req = self.requests.get(request_id)
        if req is None:
            raise AdmissionError("no such request", status=404, code="not_found")
        return req

    # -- session registry ------------------------------------------------------
    def add_session(self, session: Session) -> None:
        self.sessions[session.session_id] = session

    def session(self, session_id: int) -> Session | None:
        return self.sessions.get(session_id)

    def stop_session(self, session_id: int) -> bool:
        session = self.sessions.pop(session_id, None)
        if session is not None:
            session.state = "stopped"
        if not self.sessions and (self.grant is None or self.grant.expired()):
            self.state = AdmissionState.CLOSED
        return session is not None

    def expire_sessions(self, now: float | None = None) -> list[int]:
        now = now or time.time()
        expired = [sid for sid, s in self.sessions.items() if s.expires_at <= now]
        for sid in expired:
            self.sessions.pop(sid, None)
        return expired


# --------------------------------------------------------------------------------------
# Stream allocation
# --------------------------------------------------------------------------------------

def allocate_streams(modes: Sequence[ModeRequest]) -> list[StreamPlan]:
    """Assign one stream per UDP-carrying mode, plus a spare for each.

    The spare exists so a crashed sender child can restart without re-registering (plan §4.6):
    minting a new stream id mid-session would mean minting a new key and a new pin.
    """
    plans: list[StreamPlan] = []
    next_id = 1
    for mode in modes:
        if mode.name not in UDP_MODES:
            continue
        plans.append(
            StreamPlan(
                stream_id=next_id,
                name=mode.name,
                families=mode.families,
                rate_hz=mode.rate_hz or 1.0,
                pkt_size=mode.pkt_size,
                echo_policy=mode.echo_policy,
            )
        )
        next_id += 1
        plans.append(
            StreamPlan(
                stream_id=next_id,
                name=mode.name,
                families=mode.families,
                rate_hz=mode.rate_hz or 1.0,
                pkt_size=mode.pkt_size,
                echo_policy=mode.echo_policy,
                is_spare=True,
            )
        )
        next_id += 1
    return plans


# --------------------------------------------------------------------------------------
# Registration validation
# --------------------------------------------------------------------------------------

class RegistrationError(AdmissionError):
    """A request that is well formed but cannot be served as asked."""


def validate_modes(modes: Sequence[ModeRequest]) -> None:
    """Enforce the sizing and pacing limits at registration, not at runtime (plan §4.2).

    A datagram over 1200 B would be fragmented by the path under test, which is the one thing a
    path-measuring tool must never cause.
    """
    from config.settings import (
        MAX_PAYLOAD,
        MAX_PAYLOAD_ECHO,
        MAX_RATE_HZ_BURST,
        MAX_RATE_HZ_MEDIA,
    )

    for mode in modes:
        m = mode.normalised()
        if m.pkt_size <= 0:
            raise RegistrationError(f"{m.name}: pkt_size must be positive")
        limit = MAX_PAYLOAD_ECHO if m.echo_policy != "none" else MAX_PAYLOAD
        if m.pkt_size > limit:
            raise RegistrationError(
                f"{m.name}: pkt_size {m.pkt_size} B exceeds {limit} B "
                f"({'echo-enabled stream' if m.echo_policy != 'none' else 'plain stream'})"
            )
        rate = m.rate_hz or 0
        if rate <= 0:
            raise RegistrationError(f"{m.name}: rate must be positive")
        cap = MAX_RATE_HZ_BURST if m.name in ("video", "load") else MAX_RATE_HZ_MEDIA
        if rate > cap:
            raise RegistrationError(f"{m.name}: rate {rate} Hz exceeds the {cap} Hz cap")
        if not m.families:
            raise RegistrationError(f"{m.name}: at least one family is required")
        unknown = [f for f in m.families if f not in ("v4", "v6")]
        if unknown:
            raise RegistrationError(f"{m.name}: unknown families {unknown}")
