"""HTTP surface: health, status, and (from Phase 1e) the session/admin API.

``/health`` performs no I/O and requires no auth so a Kubernetes probe can never be blocked by
SQLite, a full disk, or the writer thread falling behind.
"""

from __future__ import annotations

import time
from typing import Any

from aiohttp import web

from src.api.security_policy import origin_guard, security_headers, server_header_scrub
from src.state import STATE


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"}, dumps=_dumps)


async def status(_request: web.Request) -> web.Response:
    payload = STATE.snapshot()
    payload["server_time_wall"] = round(time.time(), 6)
    payload["server_time_mono"] = round(time.monotonic(), 6)
    return web.json_response(payload, dumps=_dumps)


def _dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def create_app(routes: list[tuple[str, str, web.Handler]] | None = None) -> web.Application:
    """Build the aiohttp application.

    ``routes`` lets later phases attach ``(method, path, handler)`` triples without editing this
    module; Phase 0 supplies none beyond the two built-ins.
    """
    app = web.Application(middlewares=[server_header_scrub, security_headers, origin_guard])
    app.router.add_get("/health", health)
    app.router.add_get("/api/status", status)
    for method, path, handler in routes or ():
        app.router.add_route(method, path, handler)
    return app
