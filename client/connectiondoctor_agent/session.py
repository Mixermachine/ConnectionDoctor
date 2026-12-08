"""Asking the server for a session, and reporting the answer in the server's own terms.

The single rule this module exists to enforce: **admission and credential states are not network
faults.** The server distinguishes them clearly and this client must not flatten them back together:

* ``201`` — issued. The one-time handover; a session exists.
* ``202`` — pending approval, with a six-digit `request_code` for the operator. Requests expire after
  60 s; the agent polls until approved, denied or expired.
* ``503 closed`` — no grant is armed. That is an operator decision, not a broken connection.
* ``403`` — the mode or device is not in the grant. Also an operator decision.

A client that reports any of those as "connection lost" sends its user to the wrong hypothesis, which
is the exact failure this project was built to stop.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

USER_AGENT = "ConnectionDoctor-agent/0.1"
REQUEST_TTL_S = 60.0
DEFAULT_POLL_INTERVAL_S = 2.0


class SessionError(RuntimeError):
    """A transport or protocol failure — the only class that may be reported as connectivity."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(slots=True)
class Issued:
    session_id: int
    key: bytes
    duration_s: int
    families: tuple[str, ...]
    streams: list[dict[str, Any]] = field(default_factory=list)
    udp: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Issued":
        return cls(
            session_id=int(payload["session_id"]),
            key=bytes.fromhex(str(payload["key"])),
            duration_s=int(payload.get("duration_s") or 0),
            families=tuple(payload.get("families") or ()),
            streams=list(payload.get("streams") or ()),
            udp={k: int(v) for k, v in (payload.get("udp") or {}).items()},
        )


@dataclass(slots=True)
class Pending:
    request_id: str
    request_code: str
    expires_in_s: float
    modes: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Pending":
        return cls(
            request_id=str(payload["request_id"]),
            request_code=str(payload.get("request_code") or ""),
            expires_in_s=float(payload.get("expires_in_s") or REQUEST_TTL_S),
            modes=tuple(payload.get("modes") or ()),
        )


@dataclass(slots=True)
class Outcome:
    """The result of asking. `state` is the name the UI renders, not a verdict."""

    state: str  # issued | PENDING APPROVAL | DENIED | CLOSED | EXPIRED | ERROR
    issued: Issued | None = None
    pending: Pending | None = None
    detail: str = ""

    @property
    def is_network_fault(self) -> bool:
        """Only a genuine transport failure counts. Admission states never do."""
        return self.state == "ERROR"


def classify_refusal(status: int, payload: dict[str, Any]) -> Outcome:
    """Map a refusal to the state it really is. Never to 'connection problem'."""
    code = str(payload.get("code") or "")
    message = str(payload.get("error") or f"HTTP {status}")
    if status == 503 or code == "closed":
        return Outcome("CLOSED", detail="no grant is armed: an operator has not opened a window")
    if status == 403:
        return Outcome("DENIED", detail=message)
    if status == 401:
        return Outcome("DEVICE REVOKED", detail="the token is not accepted: revoked, or never existed")
    if status == 429:
        return Outcome("DENIED", detail="the grant's session limit is reached")
    if status == 413:
        return Outcome("DENIED", detail=message)
    if status == 400:
        return Outcome("ERROR", detail=message)
    return Outcome("ERROR", detail=f"unexpected answer {status}: {message}")


class SessionClient:
    """Device-token client for session creation and approval polling."""

    def __init__(
        self,
        server: str,
        token: str,
        *,
        timeout: float = 20.0,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.server = server.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.poll_interval_s = poll_interval_s
        self.sleeper = sleeper
        self.clock = clock

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.server + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            return exc.code, payload
        except urllib.error.URLError as exc:
            raise SessionError(f"cannot reach {self.server}: {exc.reason}") from exc

    # -- asking ----------------------------------------------------------------
    def request(
        self, *, modes: list[dict[str, Any]], duration_s: int
    ) -> Outcome:
        status, payload = self._request(
            "POST", "/api/sessions", {"modes": modes, "duration_s": int(duration_s)}
        )
        if status == 201:
            return Outcome("issued", issued=Issued.from_payload(payload))
        if status == 202:
            return Outcome("PENDING APPROVAL", pending=Pending.from_payload(payload),
                           detail="waiting for an operator to approve")
        return classify_refusal(status, payload)

    def session_analysis(self, session_id: int) -> dict[str, Any]:
        """Read back this session's own evidence (device route: own session only)."""
        status, payload = self._request("GET", f"/api/sessions/{session_id}/analysis")
        if status != 200:
            raise SessionError(f"analysis unavailable: {status}", status=status)
        return payload

    # -- waiting ---------------------------------------------------------------
    def await_decision(self, pending: Pending, *, deadline_s: float | None = None) -> Outcome:
        """Poll until the request is decided, or until it expires.

        Expiry is reported as `EXPIRED`, not as a failure: the operator did not answer in time, which
        is a different fact from the server being unreachable.
        """
        started = self.clock()
        limit = deadline_s if deadline_s is not None else pending.expires_in_s + 5.0
        while True:
            elapsed = self.clock() - started
            if elapsed > limit:
                return Outcome(
                    "EXPIRED",
                    pending=pending,
                    detail=f"no decision within {limit:.0f}s; the request expires on its own",
                )
            status, payload = self._request("GET", f"/api/requests/{pending.request_id}")
            state = str(payload.get("state") or "")
            if status == 200 and state == "approved":
                issued_payload = payload.get("session") or payload
                return Outcome("issued", issued=Issued.from_payload(issued_payload))
            if state == "denied":
                return Outcome("DENIED", pending=pending,
                               detail=str(payload.get("reason") or "denied by an operator"))
            if state == "expired":
                return Outcome("EXPIRED", pending=pending, detail="the request expired")
            if status not in (200, 202):
                return classify_refusal(status, payload)
            self.sleeper(self.poll_interval_s)
