"""Bearer authentication for the HTTP API.

Uniform refusal is the whole point: a missing token, a revoked token, an unknown token and a
wrong-scope token all produce the same 401 shape, so the endpoint cannot be used as an oracle for
"does this token exist". Scope checks happen per route and are 403, because that leaks nothing.
"""

from __future__ import annotations

import functools
import json
import logging
from typing import Awaitable, Callable

from aiohttp import web

from src.services.clients import Auth

log = logging.getLogger("connectiondoctor.auth")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def bearer_token(request: web.Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    token = header[7:].strip()
    return token or None


def _error(status: int, code: str, message: str) -> web.HTTPException:
    """Refusals are JSON with a machine-readable `code`, like every other error this API returns.

    They used to be `text/plain` via `HTTPForbidden(reason=...)`, so a client that parsed errors as
    JSON got a ContentTypeError instead of a code -- the refusal shape was documented as uniform and
    was not. `code` is what a caller branches on; the message is for a human reading logs.
    """
    body = json.dumps({"error": message, "code": code})
    if status == 401:
        return web.HTTPUnauthorized(text=body, content_type="application/json")
    if status == 403:
        return web.HTTPForbidden(text=body, content_type="application/json")
    return web.HTTPBadRequest(text=body, content_type="application/json")


def _unauthorized(reason: str = "unauthorized") -> web.HTTPUnauthorized:
    response = _error(401, "unauthorized", reason)
    # Never advertise a scheme the caller did not use, and never echo the token.
    response.headers["WWW-Authenticate"] = 'Bearer realm="connectiondoctor"'
    response.headers["Cache-Control"] = "no-store"
    return response


def require(scope: str | None = None) -> Callable[[Handler], Handler]:
    """Decorator enforcing a bearer token, optionally with a required scope."""

    def decorator(handler: Handler) -> Handler:
        @functools.wraps(handler)
        async def wrapper(request: web.Request) -> web.StreamResponse:
            registry = request.app.get("registry")
            if registry is None:  # pragma: no cover - wiring bug, not a user error
                raise _error(503, "auth_unavailable", "authentication unavailable")
            token = bearer_token(request)
            if token is None:
                log.info("auth: missing bearer token on %s", request.path)
                raise _unauthorized()
            auth: Auth | None = registry.authenticate(token)
            if auth is None:
                log.info("auth: rejected token on %s", request.path)
                raise _unauthorized()
            if scope is not None and auth.scope != scope:
                raise _error(403, "insufficient_scope", "insufficient scope")
            registry.touch(auth.client_id, request.remote)
            request["auth"] = auth
            return await handler(request)

        return wrapper

    return decorator


require_admin = require("admin")
require_device = require("request")


def actor_of(request: web.Request) -> str:
    auth = request.get("auth")
    return auth.label if auth else "unknown"


def src_ip_of(request: web.Request) -> str | None:
    # Behind Traefik on hostNetwork, the real peer is the proxy on the node; X-Forwarded-For's
    # first entry is the client. Recorded for the audit trail only.
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote
