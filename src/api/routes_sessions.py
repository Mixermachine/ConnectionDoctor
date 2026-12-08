"""Session and admission routes (plan §4.8).

Two authorities, enforced by route group rather than by convention:

* device routes (``/api/sessions``, ``/api/requests/{id}``) accept ``scope=request`` only;
* admin routes (``/api/admin/*``) accept ``scope=admin`` only.

A device token on an admin route is 403, and an admin token is not a measurement credential either.
"""

from __future__ import annotations

import logging
from typing import Any

from aiohttp import web

from config.settings import (
    ALL_MODES,
    MODE_CONTROL,
    MODE_WS,
    NEVER_AUTO_APPROVE,
    PRESETS,
    UDP_MODES,
    project_session_bytes,
)
from src.api.auth import actor_of, require_admin, require_device, src_ip_of
from src.services.clients import RegistryError
from src.services.sessions import AdmissionError, ModeRequest

log = logging.getLogger("connectiondoctor.api.sessions")


def _json(payload: dict[str, Any], status: int = 200) -> web.Response:
    response = web.json_response(payload, status=status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _error(message: str, *, status: int, code: str) -> web.Response:
    return _json({"error": message, "code": code}, status)


def _parse_modes(body: dict[str, Any]) -> list[ModeRequest]:
    raw = body.get("modes")
    if raw is None and body.get("preset"):
        names = PRESETS.get(str(body["preset"]), ())
        raw = [{"name": n} for n in names]
    if not isinstance(raw, list) or not raw:
        raise AdmissionError("modes must be a non-empty list (or pass a preset)")
    modes: list[ModeRequest] = []
    for item in raw:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or not item.get("name"):
            raise AdmissionError("each mode must be a name or an object with a name")
        name = str(item["name"])
        if name not in ALL_MODES:
            raise AdmissionError(f"unknown mode {name!r}", status=400, code="unknown_mode")
        families = item.get("families") or ["v4", "v6"]
        modes.append(
            ModeRequest(
                name=name,
                families=tuple(str(f) for f in families),
                rate_hz=float(item["rate_hz"]) if item.get("rate_hz") is not None else None,
                bitrate=int(item["bitrate"]) if item.get("bitrate") is not None else None,
                pkt_size=int(item.get("pkt_size", 160)),
                echo_policy=str(item.get("echo_policy", "all")),
                duration_s=int(item["duration_s"]) if item.get("duration_s") else None,
            )
        )
    return modes


# --------------------------------------------------------------------------------------
# Device routes
# --------------------------------------------------------------------------------------

@require_device
async def create_session(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    auth = request["auth"]
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(reason="body must be JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(reason="body must be an object")

    try:
        modes = _parse_modes(body)
        duration_s = int(body.get("duration_s") or 300)
        payload, status = service.request_session(
            device_label=auth.label,
            client_id=auth.client_id,
            modes=modes,
            duration_s=duration_s,
            src_ip=src_ip_of(request),
        )
    except AdmissionError as exc:
        request.app["registry"].audit(
            actor=auth.label,
            actor_kind="device",
            action="session.request",
            target=None,
            detail={"error": str(exc)},
            src_ip=src_ip_of(request),
            outcome="denied",
        )
        return _error(str(exc), status=exc.status, code=exc.code)
    return _json(payload, status)


@require_device
async def poll_request(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    auth = request["auth"]
    request_id = request.match_info["request_id"]
    try:
        payload, status = service.poll(request_id, device_label=auth.label)
    except AdmissionError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)
    return _json(payload, status)


@require_device
async def stop_session(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    auth = request["auth"]
    try:
        session_id = int(request.match_info["session_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="session_id must be an integer")
    session = service.session(session_id)
    if session is None or session.device_label != auth.label:
        # Same response for "not yours" and "not there": no session-existence oracle.
        return _error("no such session", status=404, code="not_found")
    service.stop(session_id, actor=auth.label)
    request.app["registry"].audit(
        actor=auth.label,
        actor_kind="device",
        action="session.stop",
        target=f"{session_id:016x}",
        src_ip=src_ip_of(request),
    )
    return _json({"stopped": True, "session_id": session_id})


# --------------------------------------------------------------------------------------
# Admin routes
# --------------------------------------------------------------------------------------

@require_admin
async def arm(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    registry = request.app["registry"]
    auth = request["auth"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    allowed = body.get("allowed_modes") or list(ALL_MODES)
    unknown = [m for m in allowed if m not in ALL_MODES]
    if unknown:
        return _error(f"unknown modes {unknown}", status=400, code="unknown_mode")

    try:
        grant = service.admission.arm(
            ttl_s=int(body.get("ttl_s", 3600)),
            max_sessions=int(body.get("max_sessions", 1)),
            byte_budget=int(body.get("byte_budget", 500_000_000)),
            allowed_modes=allowed,
            allowed_devices=body.get("allowed_devices") or (),
            allow_soak=bool(body.get("allow_soak", "soak" in allowed)),
            created_by=auth.label,
        )
    except AdmissionError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)

    registry.audit(
        actor=auth.label,
        actor_kind="admin",
        action="grant.arm",
        target=grant.grant_id,
        detail={
            "ttl_s": grant.ttl_s,
            "max_sessions": grant.max_sessions,
            "byte_budget": grant.byte_budget,
            "allowed_modes": list(grant.allowed_modes),
            "allowed_devices": list(grant.allowed_devices),
        },
        src_ip=src_ip_of(request),
        user_agent=request.headers.get("User-Agent"),
    )
    request.app["state"].admission_state = "armed"
    return _json({"state": "armed", "grant": grant.as_dict()})


@require_admin
async def disarm(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    auth = request["auth"]
    service.admission.disarm()
    request.app["registry"].audit(
        actor=auth.label,
        actor_kind="admin",
        action="grant.disarm",
        src_ip=src_ip_of(request),
    )
    request.app["state"].admission_state = "closed"
    return _json({"state": "closed"})


@require_admin
async def kill(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    registry = request.app["registry"]
    auth = request["auth"]
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    # Typed confirmation, enforced server-side: the console's dialog is a courtesy, not the check.
    expected = body.get("confirm") if isinstance(body, dict) else None
    if (expected or "").strip().upper() != "KILL":
        registry.audit(
            actor=auth.label,
            actor_kind="admin",
            action="kill",
            outcome="denied",
            detail={"reason": "confirmation string did not match"},
            src_ip=src_ip_of(request),
        )
        return _error('kill requires {"confirm": "KILL"}', status=400, code="confirm_required")

    result = service.kill(actor=auth.label)
    registry.audit(
        actor=auth.label,
        actor_kind="admin",
        action="kill",
        detail=result,
        src_ip=src_ip_of(request),
    )
    request.app["state"].admission_state = "closed"
    on_kill = request.app.get("on_kill")
    if on_kill is not None:
        on_kill()
    return _json({"state": "closed", **result})


@require_admin
async def list_requests(request: web.Request) -> web.Response:
    admission = request.app["sessions"].admission
    admission._expire()
    rows = [r.as_dict() for r in admission.requests.values()]
    rows.sort(key=lambda r: r["age_s"])
    return _json({"requests": rows})


@require_admin
async def approve_request(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    registry = request.app["registry"]
    auth = request["auth"]
    request_id = request.match_info["request_id"]
    try:
        result = service.approve(request_id, actor=auth.label)
    except AdmissionError as exc:
        registry.audit(
            actor=auth.label,
            actor_kind="admin",
            action="request.approve",
            target=request_id,
            outcome="denied",
            detail={"error": str(exc)},
            src_ip=src_ip_of(request),
        )
        return _error(str(exc), status=exc.status, code=exc.code)
    registry.audit(
        actor=auth.label,
        actor_kind="admin",
        action="request.approve",
        target=request_id,
        detail={"device_label": result.get("device_label")},
        src_ip=src_ip_of(request),
    )
    return _json(result)


@require_admin
async def deny_request(request: web.Request) -> web.Response:
    service = request.app["sessions"]
    registry = request.app["registry"]
    auth = request["auth"]
    request_id = request.match_info["request_id"]
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    try:
        result = service.deny(
            request_id, actor=auth.label, reason=(body or {}).get("reason")
        )
    except AdmissionError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)
    registry.audit(
        actor=auth.label,
        actor_kind="admin",
        action="request.deny",
        target=request_id,
        src_ip=src_ip_of(request),
    )
    return _json(result)


@require_admin
async def create_client(request: web.Request) -> web.Response:
    registry = request.app["registry"]
    auth = request["auth"]
    body = await request.json()
    try:
        client_id, token = registry.create(
            label=str(body.get("label", "")),
            scope=str(body.get("scope", "request")),
            created_by=auth.label,
            allowed_modes=body.get("allowed_modes"),
            byte_budget=body.get("byte_budget"),
            notes=body.get("notes"),
            src_ip=src_ip_of(request),
        )
    except RegistryError as exc:
        return _error(str(exc), status=exc.status, code="registry_error")

    response = _json({"client_id": client_id, "label": body.get("label"), "token": token}, 201)
    # The plaintext token exists exactly here, and this response must never be cached.
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@require_admin
async def list_clients(request: web.Request) -> web.Response:
    registry = request.app["registry"]
    rows = [
        {
            "client_id": r["id"],
            "label": r["label"],
            "scope": r["scope"],
            "status": r["status"],
            "created_at": r["created_at"],
            "created_by": r["created_by"],
            "revoked_at": r["revoked_at"],
            "last_seen_at": r["last_seen_at"],
            "last_seen_ip": r["last_seen_ip"],
            "allowed_modes": r["allowed_modes"],
            "byte_budget": r["byte_budget"],
            "notes": r["notes"],
        }
        for r in registry.list()
    ]
    return _json({"clients": rows})


@require_admin
async def rotate_client(request: web.Request) -> web.Response:
    registry = request.app["registry"]
    auth = request["auth"]
    client_id = int(request.match_info["client_id"])
    try:
        token = registry.rotate(client_id, actor=auth.label, src_ip=src_ip_of(request))
    except RegistryError as exc:
        return _error(str(exc), status=exc.status, code="registry_error")
    response = _json({"client_id": client_id, "token": token})
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@require_admin
async def revoke_client(request: web.Request) -> web.Response:
    registry = request.app["registry"]
    auth = request["auth"]
    client_id = int(request.match_info["client_id"])
    try:
        registry.revoke(client_id, actor=auth.label, src_ip=src_ip_of(request))
    except RegistryError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)
    return _json({"revoked": True, "client_id": client_id})


@require_admin
async def admission_status(request: web.Request) -> web.Response:
    return _json(request.app["sessions"].admission.snapshot())


@require_admin
async def detail(request: web.Request) -> web.Response:
    """Volume pre-flight the console shows before approving (plan §4.5)."""
    body = await request.json()
    try:
        modes = _parse_modes(body)
    except AdmissionError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)
    duration_s = int(body.get("duration_s") or 300)
    families = len({f for m in modes for f in m.families})
    total = project_session_bytes([m.name for m in modes], duration_s, families=families)
    return _json(
        {
            "duration_s": duration_s,
            "mode_bytes_per_s": {
                m.name: int(
                    project_session_bytes([m.name], 1, families=len(m.families))
                )
                for m in modes
            },
            "projected_bytes": total,
            "never_auto_approve": [m for m in NEVER_AUTO_APPROVE],
        }
    )


@require_device
async def session_detail(request: web.Request) -> web.Response:
    """Observed state of one of *my* sessions: what arrived, from which tuple.

    Deliberately a device route: a device may read its own session and nothing else, and "not yours"
    is indistinguishable from "not there".
    """
    service = request.app["sessions"]
    auth = request["auth"]
    try:
        session_id = int(request.match_info["session_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="session_id must be an integer")
    session = service.session(session_id)
    if session is None or session.device_label != auth.label:
        return _error("no such session", status=404, code="not_found")

    ingest = request.app.get("ingest")
    observed = ingest.session_report(session_id) if ingest is not None else {"streams": []}
    return _json(
        {
            "session_id": session_id,
            "state": session.state,
            "modes": session.modes,
            "duration_s": session.duration_s,
            "created_at": session.created_at,
            "expires_at": session.expires_at,
            "byte_budget": session.byte_budget,
            "streams": [
                {
                    "stream_id": plan.stream_id,
                    "name": plan.name,
                    "families": list(plan.families),
                    "is_spare": plan.is_spare,
                }
                for plan in session.streams
            ],
            "observed": observed,
        }
    )


# --------------------------------------------------------------------------------------
# Admin read routes: what a finished run actually recorded.
#
# Without these, analysing a 10-minute run means `kubectl exec` + sqlite3, which the owner cannot
# reproduce and which cannot be re-run against stored results. Read-only, admin scope, bounded.
# --------------------------------------------------------------------------------------

MAX_SESSIONS_PAGE = 200
MAX_ANALYSIS_ROWS = 20000


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    """Clamp a query parameter. An unbounded limit on a bucket table is a memory exhaustion."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _row_dict(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


@require_device
async def whoami(request: web.Request) -> web.Response:
    """What this token is, for `connectiondoctor-agent enroll`.

    A device route rather than an admin one: the client needs to confirm *its own* identity, not to
    enumerate others. Deliberately minimal -- label, scope, allowed modes -- so an enrolled agent
    cannot use it to learn about the deployment.
    """
    auth = request["auth"]
    return _json(
        {
            "label": auth.label,
            "scope": getattr(auth, "scope", None),
            "client_id": getattr(auth, "client_id", None),
            # The token's own mode restriction, if any. Empty means "whatever the grant allows" --
            # an agent must not read an empty list as "no modes permitted".
            "allowed_modes": list(getattr(auth, "allowed_modes", ()) or ()),
        }
    )


@require_admin
async def admin_list_sessions(request: web.Request) -> web.Response:
    """Recent sessions, newest first. Enough to find a run; not enough to analyse one."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    limit = _bounded(request.query.get("limit"), 50, 1, MAX_SESSIONS_PAGE)
    rows = repository.recent_sessions(limit)
    sessions = [
        {
            "session_id": row.session_id,
            "device_label": row.device_label,
            "created_at": row.created_at,
            "closed_at": row.closed_at,
            "state": row.state,
            "modes": row.modes,
            "duration_s": row.duration_s,
            "grant_id": row.grant_id,
        }
        for row in rows
    ]
    return _json({"sessions": sessions, "count": len(sessions), "limit": limit})


def _analysis_payload(
    repository: Any, session_id: int, *, limit: int, since: str | None
) -> tuple[dict[str, Any] | None, web.Response | None]:
    """One implementation of "what did this session record", used by both read routes.

    Two callers, one shape: an admin reading any session, and a device reading its own. Two
    implementations would drift, and the drift would be invisible until somebody compared reports.
    """
    session = repository.session(session_id)
    if session is None:
        return None, None

    buckets = [_row_dict(r) for r in repository.bucket_rows(session_id)]
    truncated = len(buckets) > limit
    buckets = buckets[:limit]
    if since is not None:
        try:
            floor = float(since)
        except ValueError:
            raise web.HTTPBadRequest(reason="since_ts must be a number")
        buckets = [b for b in buckets if b["bucket_ts"] >= floor]

    rx_total = sum(int(b.get("rx") or 0) for b in buckets)
    ring_dropped = sum(int(b.get("ring_dropped") or 0) for b in buckets)
    identity = {
        "bucket_rx_sum": rx_total,
        "bucket_ring_dropped_sum": ring_dropped,
        "buckets_truncated": truncated,
        "per_stream": {},
    }
    for b in buckets:
        key = f"{b['stream_id']}:{b['family']}"
        entry = identity["per_stream"].setdefault(key, {"rx": 0, "ring_dropped": 0})
        entry["rx"] += int(b.get("rx") or 0)
        entry["ring_dropped"] += int(b.get("ring_dropped") or 0)

    return (
        {
            "session": {
                "session_id": session.session_id,
                "device_label": session.device_label,
                "created_at": session.created_at,
                "closed_at": session.closed_at,
                "state": session.state,
                "modes": session.modes,
                "duration_s": session.duration_s,
                "grant_id": session.grant_id,
            },
            "streams": [_row_dict(r) for r in repository.streams(session_id)],
            "buckets_1s": buckets,
            "gaps": [_row_dict(r) for r in repository.gaps(session_id)],
            "registrations": [_row_dict(r) for r in repository.registrations(session_id)],
            "send_ledger": [_row_dict(r) for r in repository.ledger_segments(session_id)],
            "identity": identity,
            "limits": {"limit": limit, "since_ts": since},
        },
        None,
    )


@require_device
async def my_session_analysis(request: web.Request) -> web.Response:
    """A device reading its own finished session.

    Exists so an unattended runner needs no admin credential at all: it creates a session with a
    device token, measures, and reads back its own evidence. "Not yours" is 404, not 403 -- the same
    rule the live detail route already follows, so the endpoint cannot be used to probe which
    session ids exist.
    """
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    auth = request["auth"]
    try:
        session_id = int(request.match_info["session_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="session_id must be an integer")
    session = repository.session(session_id)
    if session is None or session.device_label != auth.label:
        return _error("no such session", status=404, code="not_found")
    limit = _bounded(request.query.get("limit"), MAX_ANALYSIS_ROWS, 1, MAX_ANALYSIS_ROWS)
    payload, error = _analysis_payload(
        repository, session_id, limit=limit, since=request.query.get("since_ts")
    )
    if error is not None:
        return error
    return _json(payload or {})


@require_admin
async def admin_session_analysis(request: web.Request) -> web.Response:
    """Everything the analyser needs for one finished session, in one response."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    try:
        session_id = int(request.match_info["session_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="session_id must be an integer")
    if repository.session(session_id) is None:
        return _error("no such session", status=404, code="not_found")
    limit = _bounded(request.query.get("limit"), MAX_ANALYSIS_ROWS, 1, MAX_ANALYSIS_ROWS)
    payload, error = _analysis_payload(
        repository, session_id, limit=limit, since=request.query.get("since_ts")
    )
    if error is not None:
        return error
    return _json(payload or {})



# ---------------------------------------------------------------------------------------
# Phase 5a: the read surfaces the console needs, and the one delete that has a guard.
# ---------------------------------------------------------------------------------------

AUDIT_PAGE_MAX = 500
"""The audit page is clamped: the caller supplies the number, and an unbounded LIMIT on an
append-only table that only grows is a memory exhaustion with a friendly name."""


def _audit_row(row: Any) -> dict[str, Any]:
    """One audit row, with any credential-shaped field removed before it leaves the process.

    The audit trail records that a token was created, never the token. If a future change ever puts a
    secret in `detail`, this is the second line of defence and it is deliberate: an audit screen is
    exactly where a leaked token would sit unnoticed.
    """
    detail = row["detail"]
    try:
        import json as _json_mod

        parsed = _json_mod.loads(detail) if isinstance(detail, str) and detail else (detail or {})
    except ValueError:
        parsed = {"unparsed": detail}
    if isinstance(parsed, dict):
        parsed = {
            key: ("[redacted]" if any(word in key.lower() for word in
                                     ("token", "secret", "password", "plaintext", "hash"))
                  else value)
            for key, value in parsed.items()
        }
    return {
        "id": row["id"],
        "ts": row["ts"],
        "ts_iso": row["ts_iso"],
        "actor": row["actor"],
        "actor_kind": row["actor_kind"],
        "action": row["action"],
        "target": row["target"],
        "outcome": row["outcome"],
        "src_ip": row["src_ip"],
        "detail": parsed,
    }


@require_admin
async def admin_session_dashboard(request: web.Request) -> web.Response:
    """Per-mode cards for one session, composed by `src.analysis.dashboard`.

    Separate from `/analysis` on purpose: that route returns evidence for an analyser, this one returns
    an answer for a person, and the two have different shapes and different consumers. Keeping them
    apart means the dashboard cannot accidentally become the thing the analyser trusts.
    """
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    try:
        session_id = int(request.match_info["session_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="session_id must be an integer")
    session = repository.session(session_id)
    if session is None:
        return _error("no such session", status=404, code="not_found")

    from src.analysis.dashboard import build_mode_cards

    payload = build_mode_cards(
        session={
            "session_id": session.session_id,
            "modes": session.modes,
            "state": session.state,
        },
        streams=[_row_dict(r) for r in repository.streams(session_id)],
        buckets=[_row_dict(r) for r in repository.bucket_rows(session_id)],
        gaps=[_row_dict(r) for r in repository.gaps(session_id)],
        ledger_segments=[_row_dict(r) for r in repository.ledger_segments(session_id)],
    )
    payload["session"] = {
        "session_id": session.session_id,
        "device_label": session.device_label,
        "created_at": session.created_at,
        "closed_at": session.closed_at,
        "state": session.state,
        "grant_id": session.grant_id,
    }
    return _json(payload)


def _session_evidence(repository: Any, session_id: int) -> tuple[Any, dict[str, Any]] | None:
    """The rows a document needs, or None when the session does not exist."""
    session = repository.session(session_id)
    if session is None:
        return None
    return session, {
        "buckets": [_row_dict(r) for r in repository.bucket_rows(session_id)],
        "gaps": [_row_dict(r) for r in repository.gaps(session_id)],
        "streams": [_row_dict(r) for r in repository.streams(session_id)],
        "ledger": [_row_dict(r) for r in repository.ledger_segments(session_id)],
    }


def _expected_per_second(streams: list[dict[str, Any]], buckets: list[dict[str, Any]]) -> dict[str, int]:
    """Nominal packets per second per family, from the issued plan.

    Only used to mark seconds that are short. A stream with no rate contributes nothing rather than a
    guessed number, because a wrong expectation turns a healthy second into a reported fault.
    """
    totals: dict[str, int] = {}
    families = {str(b.get("family")) for b in buckets if b.get("family")}
    # Only streams that actually carried something contribute an expectation. A granted mode that
    # never sent would otherwise inflate the target and mark EVERY second short -- a fabricated fault
    # report on a run that behaved exactly as configured. A stream that was entirely dead is reported
    # by the dashboard as "nothing arrived", which is the honest place for it.
    carrying = {
        (int(b.get("stream_id") or 0), str(b.get("family")))
        for b in buckets
        if int(b.get("rx") or 0) > 0
    }
    for stream in streams:
        rate = stream.get("rate_hz")
        if not rate:
            continue
        try:
            rate_value = float(rate)
        except (TypeError, ValueError):
            continue
        stream_families = stream.get("families") or []
        if isinstance(stream_families, str):
            try:
                import json as _json

                stream_families = _json.loads(stream_families)
            except ValueError:
                stream_families = []
        for family in stream_families:
            key = (int(stream.get("stream_id") or 0), str(family))
            if str(family) in families and key in carrying:
                totals[str(family)] = totals.get(str(family), 0) + int(round(rate_value))
    return totals


@require_admin
async def admin_stall_timeline(request: web.Request) -> web.Response:
    """`stall-timeline.md`, the document an ISP ticket attaches."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    session_id = int(request.match_info["session_id"])
    found = _session_evidence(repository, session_id)
    if found is None:
        return _error("no such session", status=404, code="not_found")
    session, evidence = found

    from src.analysis.dashboard import build_mode_cards
    from src.export.stall_timeline import render_stall_timeline

    cards = build_mode_cards(
        session={"session_id": session.session_id, "modes": session.modes,
                 "state": session.state},
        streams=evidence["streams"],
        buckets=evidence["buckets"],
        gaps=evidence["gaps"],
        ledger_segments=evidence["ledger"],
    )
    # Only a server-recorded expectation may mark a second short. The nominal rate is NOT a
    # per-second threshold: a healthy 50 Hz second holds 48-50 packets, so comparing against 50
    # marked almost every second short on a run that behaved exactly as configured. An invented
    # threshold produces invented faults.
    recorded = {
        str(b.get("family")): int(b.get("expected") or 0)
        for b in evidence["buckets"]
        if int(b.get("expected") or 0) > 0
    }
    document = render_stall_timeline(
        session={
            "session_id": session.session_id,
            "device_label": session.device_label,
            "modes": session.modes,
            "state": session.state,
            "created_at": session.created_at,
            "closed_at": session.closed_at,
            "grant_id": session.grant_id,
            "build_sha": request.app.get("build_sha", "unknown"),
        },
        buckets=evidence["buckets"],
        gaps=evidence["gaps"],
        cards=cards,
        expected_per_second=recorded or None,
    )
    return web.Response(
        text=document,
        content_type="text/markdown",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="stall-timeline-{session_id}.md"',
            "Cache-Control": "no-store",
        },
    )


@require_admin
async def admin_export_csv(request: web.Request) -> web.Response:
    """The same evidence as CSV, for a spreadsheet. Empty cells, never zeros."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    session_id = int(request.match_info["session_id"])
    found = _session_evidence(repository, session_id)
    if found is None:
        return _error("no such session", status=404, code="not_found")

    from src.export.stall_timeline import render_csv

    return web.Response(
        text=render_csv(found[1]["buckets"]),
        content_type="text/csv",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="session-{session_id}.csv"',
            "Cache-Control": "no-store",
        },
    )


RETENTION_CONFIRM = "prune"
"""The confirmation string is checked server-side, not in the page.

A browser check is a courtesy to the operator; the server check is the guard. Without it, a wrong
confirmation would still delete data whenever the request did not come from the page.
"""


def _retention_policy(settings: Any) -> Any:
    from src.services.retention import Policy

    return Policy(
        retention_days=float(getattr(settings, "retention_days", 7)),
        retention_bytes=int(getattr(settings, "retention_bytes", 5 * 1024**3)),
    )


@require_admin
async def admin_retention(request: web.Request) -> web.Response:
    """Usage and a prune preview. Reads only: no DELETE, no VACUUM."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    from src.services.retention import preview

    policy = _retention_policy(request.app["settings"])
    payload = preview(repository._conn, policy)
    payload["usage"] = repository.counts()
    return _json(payload)


@require_admin
async def admin_retention_prune(request: web.Request) -> web.Response:
    """Prune by age, then enforce the size cap. Requires an explicit confirmation."""
    repository = request.app.get("repository")
    if repository is None:  # pragma: no cover - wiring bug
        return _error("session store unavailable", status=503, code="unavailable")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if str(body.get("confirm") or "") != RETENTION_CONFIRM:
        return _error(
            f'pruning requires {{"confirm": "{RETENTION_CONFIRM}"}}',
            status=400,
            code="confirmation_required",
        )
    from src.services.retention import apply as apply_prune

    auth = request["auth"]
    policy = _retention_policy(request.app["settings"])
    result = apply_prune(repository._conn, policy)
    # The audit row is written after the mutation succeeds, and records what was removed.
    registry = request.app.get("registry")
    if registry is not None:
        try:
            registry.audit_external(
                actor=auth.label,
                action="retention.prune",
                target="sessions",
                detail={
                    "deleted_sessions": result["deleted_sessions"],
                    "deleted_by_age": result["deleted_by_age"],
                    "deleted_by_size": result["deleted_by_size"],
                },
                src_ip=src_ip_of(request),
            )
        except Exception:  # pragma: no cover - audit must not undo a completed prune
            log.exception("could not record the prune in the audit trail")
    return _json(result)


@require_admin
async def admin_audit(request: web.Request) -> web.Response:
    """Read-only over an append-only table. There is no POST, PUT or DELETE here, by design."""
    repository = request.app["repository"]
    try:
        limit = int(request.query.get("limit", "200"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return _error("limit and offset must be integers", status=400, code="bad_request")
    limit = max(1, min(limit, AUDIT_PAGE_MAX))
    offset = max(0, offset)
    rows = [_audit_row(row) for row in repository.audit_page(limit=limit, offset=offset)]
    return _json({"audit": rows, "limit": limit, "offset": offset, "read_only": True})


@require_admin
async def admin_grants(request: web.Request) -> web.Response:
    """The active grant, and what past grants actually produced.

    The history comes from the sessions table rather than a grants table, because the grant is
    process-lifetime state (a deploy clears it) and a session row is the durable record of what it
    permitted. A grant with no sessions is shown as exactly that, not as "unused".
    """
    sessions = request.app["sessions"]
    repository = request.app["repository"]
    snapshot = sessions.admission.snapshot()
    history: dict[str, dict[str, Any]] = {}
    for row in repository.grant_history():
        history[row["grant_id"]] = {
            "grant_id": row["grant_id"],
            "sessions": row["sessions"],
            "first_started_at": row["first_started_at"],
            "last_started_at": row["last_started_at"],
        }
    active = snapshot.get("grant")
    if active:
        history.setdefault(
            active["grant_id"],
            {"grant_id": active["grant_id"], "sessions": 0,
             "first_started_at": None, "last_started_at": None},
        )
    return _json(
        {
            "active": active,
            "admission_state": snapshot["state"],
            "history": sorted(
                history.values(), key=lambda item: item["last_started_at"] or 0, reverse=True
            ),
        }
    )


SERVER_FIELDS = (
    "environment",
    "udp_port",
    "api_port",
    "api_host",
    "admit_all",
    "echo_max_hz",
    "echo_queue_max",
    "session_byte_budget",
    "session_max_duration_s",
    "gap_threshold_ms",
    "max_rate_hz_media",
    "max_rate_hz_burst",
    "retention_days",
    "retention_bytes",
)


# Modes with no implementation behind them. The arming UI must say so, because a checkbox that looks
# available is a promise that the mode will measure something -- and `ws` and `control` measure nothing
# (findings F1). Kept next to the route rather than in the page so the page cannot drift from the API.
_UNIMPLEMENTED_MODES: dict[str, str] = {
    MODE_WS: "no server-side implementation: no socket is opened, so arming it measures nothing",
    MODE_CONTROL: "a named cell with reasons and labelled substitutes, not a separate probe",
}


@require_admin
async def admin_modes(request: web.Request) -> web.Response:
    """What can actually be armed, and what each mode means. The console renders its checkboxes from
    this so that adding a mode on the server does not require editing a page."""
    modes = []
    for name in ALL_MODES:
        note = _UNIMPLEMENTED_MODES.get(name)
        modes.append({
            "name": name,
            "implemented": note is None,
            "note": note or "",
        })
    return _json({
        "modes": modes,
        "presets": {name: list(values) for name, values in PRESETS.items()},
        "never_auto_approve": sorted(NEVER_AUTO_APPROVE),
    })


@require_admin
async def admin_server(request: web.Request) -> web.Response:
    """What this server is configured to do, by whitelist.

    A whitelist, not a blacklist: a setting added later is invisible here until someone decides it is
    safe to show, which is the correct default for a page that renders in a browser. The HMAC secret,
    the bootstrap hash and any token never appear because they are not in the list.
    """
    settings = request.app["settings"]
    shown = {}
    for name in SERVER_FIELDS:
        if hasattr(settings, name):
            shown[name] = getattr(settings, name)
    # ALL_MODES holds names, not objects: `mode.name` was an AttributeError that turned this view
    # into a 500. The defaults come from ModeRequest, so this view cannot drift from what a request
    # actually gets.
    modes = [
        {
            "name": name,
            "udp": name in UDP_MODES,
            "families": list(ModeRequest(name=name).families),
            "default_rate_hz": ModeRequest(name=name).normalised().rate_hz,
            "never_auto_approve": name in NEVER_AUTO_APPROVE,
        }
        for name in ALL_MODES
    ]
    snapshot = request.app["sessions"].admission.snapshot()
    return _json(
        {
            "settings": shown,
            "modes": modes,
            "presets": {name: list(names) for name, names in PRESETS.items()},
            "admission": snapshot,
            "build_sha": request.app.get("build_sha", "unknown"),
        }
    )


@require_admin
async def delete_client(request: web.Request) -> web.Response:
    """Deleting a token. The last-admin guard is in the registry, not here.

    Sessions reference clients with ON DELETE SET NULL, so measurement rows survive the deletion --
    evidence outlives the credential that produced it.
    """
    registry = request.app["registry"]
    auth = request["auth"]
    client_id = int(request.match_info["client_id"])
    try:
        registry.delete(client_id, actor=auth.label, src_ip=src_ip_of(request))
    except RegistryError as exc:
        return _error(str(exc), status=exc.status, code=exc.code)
    return _json({"deleted": True, "client_id": client_id})


ROUTES: list[tuple[str, str, Any]] = [
    ("GET", "/api/sessions/{session_id}", session_detail),
    ("GET", "/api/sessions/{session_id}/analysis", my_session_analysis),
    ("GET", "/api/me", whoami),
    ("POST", "/api/sessions", create_session),
    ("POST", "/api/sessions/{session_id}/stop", stop_session),
    ("GET", "/api/requests/{request_id}", poll_request),
    ("POST", "/api/admin/arm", arm),
    ("POST", "/api/admin/disarm", disarm),
    ("POST", "/api/admin/kill", kill),
    ("GET", "/api/admin/status", admission_status),
    ("GET", "/api/admin/requests", list_requests),
    ("POST", "/api/admin/requests/{request_id}/approve", approve_request),
    ("POST", "/api/admin/requests/{request_id}/deny", deny_request),
    ("GET", "/api/admin/requests/preflight", detail),
    ("POST", "/api/admin/clients", create_client),
    ("GET", "/api/admin/clients", list_clients),
    ("POST", "/api/admin/clients/{client_id}/rotate", rotate_client),
    ("POST", "/api/admin/clients/{client_id}/revoke", revoke_client),
    ("GET", "/api/admin/sessions", admin_list_sessions),
    ("GET", "/api/admin/sessions/{session_id}/analysis", admin_session_analysis),
    ("GET", "/api/admin/sessions/{session_id}/dashboard", admin_session_dashboard),
    ("GET", "/api/admin/sessions/{session_id}/stall-timeline", admin_stall_timeline),
    ("GET", "/api/admin/sessions/{session_id}/export.csv", admin_export_csv),
    ("GET", "/api/admin/retention", admin_retention),
    ("POST", "/api/admin/retention/prune", admin_retention_prune),
    ("GET", "/api/admin/audit", admin_audit),
    ("GET", "/api/admin/grants", admin_grants),
    ("GET", "/api/admin/modes", admin_modes),
    ("GET", "/api/admin/server", admin_server),
    ("DELETE", "/api/admin/clients/{client_id}", delete_client),
]
