"""HTTP surface: health, status, and (from Phase 1e) the session/admin API.

``/health`` performs no I/O and requires no auth so a Kubernetes probe can never be blocked by
SQLite, a full disk, or the writer thread falling behind.
"""

from __future__ import annotations

import time
from typing import Any

from pathlib import Path

from aiohttp import web

from src.api.pages import render_status_page
from src.api.security_policy import origin_guard, security_headers, server_header_scrub
from src.state import STATE


_STATIC_DIR = Path(__file__).with_name("static")
_STATIC_TYPES = {".css": "text/css", ".svg": "image/svg+xml", ".js": "text/javascript"}


async def index(_request: web.Request) -> web.Response:
    """The root page. Server-rendered, so it is correct on load with no JavaScript and no fetch."""
    body = render_status_page(STATE.snapshot())
    response = web.Response(text=body, content_type="text/html", charset="utf-8")
    response.headers["Cache-Control"] = "no-store"
    return response


async def static_file(request: web.Request) -> web.Response:
    """Serve the stylesheet from the same origin (the CSP forbids inline styles)."""
    name = request.match_info["name"]
    # Whitelist by extension and reject any path traversal: this endpoint is unauthenticated.
    if "/" in name or "\\" in name or ".." in name:
        raise web.HTTPNotFound()
    path = _STATIC_DIR / name
    if path.suffix not in _STATIC_TYPES or not path.is_file():
        raise web.HTTPNotFound()
    return web.Response(
        body=path.read_bytes(),
        content_type=_STATIC_TYPES[path.suffix],
        headers={"Cache-Control": "public, max-age=300"},
    )


async def console_page(_request: web.Request) -> web.Response:
    """The admin console shell.

    Unauthenticated on purpose, and safe because it carries no data: every value is fetched by
    `console.js` with the admin token the operator pastes in. A page that needed a Bearer header to
    *load* could not be opened in a browser at all, and the plan cut cookies and logins.
    """
    from src.api.pages import CONSOLE_HTML

    return web.Response(text=CONSOLE_HTML, content_type="text/html", charset="utf-8")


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
    app.router.add_get("/", index)
    app.router.add_get("/static/{name}", static_file)
    app.router.add_get("/health", health)
    app.router.add_get("/console", console_page)
    app.router.add_get("/api/status", status)
    for method, path, handler in routes or ():
        app.router.add_route(method, path, handler)
    return app
