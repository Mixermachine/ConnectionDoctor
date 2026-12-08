"""SessionService: registration, key issuance, and the one-time handover.

This is where admission, the registry, the writer and the persistence model meet. The rule that
shapes the class: **the key is handed over once, to the requesting device only.** So issuance is
recorded on the request, the payload is stored in memory until it is collected, and a second
collection attempt is refused rather than served.

Registration is persisted *before* the response (salt, session row, stream rows, pin rows), which is
what makes the "survives a pod restart" claim in §4.6 true instead of aspirational.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Sequence

from config.settings import settings
from src.services.sessions import (
    SALT_LEN,
    Admission,
    AdmissionError,
    ModeRequest,
    Session,
    StreamPlan,
    allocate_streams,
    derive_session_key,
    validate_modes,
)
from src.storage.repository import (
    q_insert_session,
    q_insert_session_key,
    q_insert_stream,
)
from src.udp.protocol import random_session_id

log = logging.getLogger("connectiondoctor.service")


@dataclass(slots=True)
class Issued:
    """Everything the client needs, held until it is collected exactly once."""

    request_id: str
    device_label: str
    session_id: int
    payload: dict[str, Any]
    collected_at: float | None = None


class SessionService:
    def __init__(
        self,
        *,
        admission: Admission,
        writer: Any,
        master_key: bytes,
        on_issue: Any | None = None,
        on_stop: Any | None = None,
    ) -> None:
        self.admission = admission
        self.writer = writer
        self.master_key = master_key
        # Callbacks, not route-level hooks: a session must become ingestible the moment its key is
        # issued, whichever path issued it (auto-approve, admin approve, or a poll).
        self.on_issue = on_issue
        self.on_stop = on_stop
        self._issued: dict[str, Issued] = {}
        self._sessions: dict[int, Session] = {}

    # -- request path ----------------------------------------------------------
    def request_session(
        self,
        *,
        device_label: str,
        client_id: int | None,
        modes: Sequence[ModeRequest],
        duration_s: int,
        src_ip: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        validate_modes(modes)
        req = self.admission.request_session(
            device_label=device_label,
            client_id=client_id,
            modes=modes,
            duration_s=duration_s,
            src_ip=src_ip,
            max_duration_s=settings.session_duration_cap_s,
            max_duration_soak_s=settings.session_duration_cap_soak_s,
        )
        if req.state == "approved":
            issued = self.issue(req.request_id, actor="auto:grant")
            view = self._pending_view(req)
            if issued.collected_at is None:
                # The 201 is the one-time handover, so an auto-approved request does not need a
                # second round trip — but the "handed over once" rule still lives in one place.
                issued.collected_at = time.time()
                view["handover"] = "issued"
                view.update(issued.payload)
            return view, 201
        log.info(
            "session request %s from %r pending approval (modes=%s, ~%.1f MB)",
            req.request_id,
            req.device_label,
            ",".join(m.name for m in req.modes),
            req.bytes_estimate / 1e6,
        )
        return self._pending_view(req), 202

    def _pending_view(self, req) -> dict[str, Any]:
        view = req.as_dict()
        # The request code is the operator's confirmation handle. It is not a credential: it
        # cannot be exchanged for anything without an admin token.
        view["request_id"] = req.request_id
        return view

    # -- approval --------------------------------------------------------------
    def approve(self, request_id: str, *, actor: str) -> dict[str, Any]:
        req = self.admission.approve(request_id, actor=actor)
        self.issue(request_id, actor=actor)
        return req.as_dict()

    def deny(self, request_id: str, *, actor: str, reason: str | None = None) -> dict[str, Any]:
        req = self.admission.deny(request_id, actor=actor, reason=reason)
        return req.as_dict()

    # -- issuance --------------------------------------------------------------
    def issue(self, request_id: str, *, actor: str) -> Issued:
        """Create the session, derive its key, persist the registration, and hold the payload."""
        if request_id in self._issued:
            return self._issued[request_id]

        req = self.admission.requests.get(request_id)
        if req is None:
            raise AdmissionError("no such request", status=404, code="not_found")
        if req.state != "approved":
            raise AdmissionError(f"request is {req.state}", status=409, code="not_approved")

        session_id = random_session_id()
        salt = secrets.token_bytes(SALT_LEN)
        key = derive_session_key(self.master_key, salt, session_id)
        streams = allocate_streams(req.modes)
        families = sorted({f for m in req.modes for f in m.families})
        grant = self.admission.grant
        byte_budget = min(
            req.bytes_estimate or settings.session_byte_budget,
            grant.byte_budget if grant else settings.session_byte_budget,
            settings.session_byte_budget,
        )

        session = Session(
            session_id=session_id,
            device_label=req.device_label,
            client_id=req.client_id,
            modes=[m.name for m in req.modes],
            streams=streams,
            key=key,
            salt=salt,
            created_at=time.time(),
            duration_s=req.duration_s,
            byte_budget=byte_budget,
            grant_id=grant.grant_id if grant else None,
            bytes_estimate=req.bytes_estimate,
        )
        for plan in streams:
            # A small headroom over nominal rate: jitter in the pacer must not trip the bucket,
            # but a 4x flood still must (that is the T4 signal).
            session.pps_budget[plan.stream_id] = max(
                plan.rate_hz * 4.0, min(settings.stream_pps_cap, 200.0)
            )

        self._persist(session, req, grant_id=session.grant_id)
        self.admission.add_session(session)
        self._sessions[session_id] = session
        req.session_id = session_id
        if self.on_issue is not None:
            self.on_issue(session)

        payload = {
            "session_id": session_id,
            "salt": salt.hex(),
            "key": key.hex(),
            "expires_at": session.expires_at,
            "duration_s": session.duration_s,
            "byte_budget": byte_budget,
            "udp": {"v4": settings.udp_port, "v6": settings.udp_port},
            "families": families,
            "streams": [
                {
                    "stream_id": p.stream_id,
                    "name": p.name,
                    "families": list(p.families),
                    "rate_hz": p.rate_hz,
                    "pkt_size": p.pkt_size,
                    "echo_policy": p.echo_policy,
                    "is_spare": p.is_spare,
                }
                for p in streams
            ],
        }
        issued = Issued(request_id=request_id, device_label=req.device_label,
                        session_id=session_id, payload=payload)
        self._issued[request_id] = issued
        log.info(
            "issued session %016x to %r (%d stream(s), %ss, budget %.1f MB) by %s",
            session_id,
            req.device_label,
            len(streams),
            session.duration_s,
            byte_budget / 1e6,
            actor,
        )
        return issued

    def _persist(self, session: Session, req, *, grant_id: str | None) -> None:
        w = self.writer
        w.submit(
            *q_insert_session(
                session_id=session.session_id,
                client_id=session.client_id,
                device_label=session.device_label,
                modes=session.modes,
                duration_s=session.duration_s,
                byte_budget=session.byte_budget,
                bytes_estimate=session.bytes_estimate,
                remote_addr=req.src_ip,
                client_version=None,
                grant_id=grant_id,
            )
        )
        w.submit(
            *q_insert_session_key(
                session_id=session.session_id,
                salt=session.salt,
                hkdf_info=str(session.session_id),
            )
        )
        for plan in session.streams:
            w.submit(
                *q_insert_stream(
                    session_id=session.session_id,
                    stream_id=plan.stream_id,
                    mode_name=plan.name,
                    rate_hz=plan.rate_hz,
                    payload_len=plan.pkt_size,
                    echo_policy=plan.echo_policy,
                    families=plan.families,
                    params={"is_spare": plan.is_spare},
                    is_spare=plan.is_spare,
                )
            )

    # -- handover --------------------------------------------------------------
    def poll(self, request_id: str, *, device_label: str) -> tuple[dict[str, Any], int]:
        """Return the request state; on approval, hand the key over exactly once."""
        req = self.admission.requests.get(request_id)
        if req is None:
            raise AdmissionError("no such request", status=404, code="not_found")
        if req.device_label != device_label:
            # Same uniform refusal as an unknown request: no device-existence oracle.
            raise AdmissionError("no such request", status=404, code="not_found")

        view = req.as_dict()
        if req.state != "approved":
            return view, 200

        issued = self._issued.get(request_id)
        if issued is None:
            issued = self.issue(request_id, actor="poll")
        if issued.collected_at is not None:
            view["handover"] = "collected"
            view["hint"] = "credentials were collected once; re-enrol a device for a new session"
            return view, 200

        issued.collected_at = time.time()
        view["handover"] = "issued"
        view.update(issued.payload)
        return view, 200

    # -- teardown --------------------------------------------------------------
    def _persist_state(self, session_id: int, state: str) -> None:
        """Write the session's terminal state to the database.

        `q_set_session_state` existed and was called from nowhere, so every session row stayed
        `active` forever. Consequences, all of them real: retention could never prune a session
        (they all looked in progress), the console listed finished runs as live, and
        `active_sessions` counted history.
        """
        from src.storage.repository import q_set_session_state

        try:
            self.writer.submit(*q_set_session_state(session_id=session_id, state=state))
        except Exception:  # pragma: no cover - bookkeeping must not break a stop
            log.exception("could not persist state %r for session %016x", state, session_id)

    def expire_sessions(self, *, now: float | None = None) -> list[int]:
        """Expire finished sessions and persist that, in one place."""
        expired = self.admission.expire_sessions(now)
        for session_id in expired:
            self._persist_state(session_id, "expired")
        return expired

    def stop(self, session_id: int, *, actor: str) -> bool:
        stopped = self.admission.stop_session(session_id)
        self._sessions.pop(session_id, None)
        if stopped:
            self._persist_state(session_id, "stopped")
        if self.on_stop is not None:
            self.on_stop(session_id)
        for issued in self._issued.values():
            if issued.session_id == session_id:
                issued.collected_at = issued.collected_at or time.time()
        log.info("session %016x stopped by %s", session_id, actor)
        return stopped

    def kill(self, *, actor: str) -> dict[str, Any]:
        session_ids = list(self._sessions)
        result = self.admission.kill()
        for session_id in list(self._sessions):
            self._persist_state(session_id, "stopped")
        self._sessions.clear()
        if self.on_stop is not None:
            for session_id in session_ids:
                self.on_stop(session_id)
        for issued in self._issued.values():
            issued.collected_at = issued.collected_at or time.time()
        log.warning("kill switch by %s: %s", actor, result)
        return result

    def session(self, session_id: int) -> Session | None:
        return self._sessions.get(session_id)

    def active_sessions(self) -> list[Session]:
        return list(self._sessions.values())

    def reuse_spare(self, session_id: int, mode_name: str) -> StreamPlan | None:
        """Hand a restarted sender child its pre-allocated spare stream (plan §4.6)."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        for plan in session.streams:
            if plan.is_spare and plan.name == mode_name:
                return plan
        return None
