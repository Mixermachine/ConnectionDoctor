"""Security policy helpers: response headers and the write-request origin check.

Plan §8.9: CSP ``default-src 'self'``, HSTS, no-sniff, no inline handlers, ``Origin`` check on
writes. Applied to the API and the console alike.
"""

from __future__ import annotations

from aiohttp import web

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _is_https(request: web.Request) -> bool:
    if request.secure:
        return True
    forwarded = request.headers.get("X-Forwarded-Proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


def _is_loopback_host(host: str) -> bool:
    host = host.split(":")[0].strip("[]").lower()
    return host in {"127.0.0.1", "::1", "localhost"}


@web.middleware
async def security_headers(request: web.Request, handler):
    response = await handler(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", CSP)
    if _is_https(request):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
        )
    if not _is_loopback_host(request.host or ""):
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    return response


@web.middleware
async def origin_guard(request: web.Request, handler):
    """Reject cross-site writes.

    There are no cookies, so the risk is a browser attaching a stolen bearer header from another
    origin; ``Origin``/``Sec-Fetch-Site`` is the cheap check that stops it. Same-origin and
    non-browser clients (no ``Origin`` at all) pass.
    """
    if request.method not in SAFE_METHODS:
        origin = request.headers.get("Origin")
        fetch_site = request.headers.get("Sec-Fetch-Site", "")
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            raise web.HTTPForbidden(reason="cross-site request refused")
        if origin and origin != "null":
            origin_host = origin.split("//", 1)[-1].rstrip("/")
            if origin_host != (request.host or ""):
                raise web.HTTPForbidden(reason="cross-origin request refused")
    return await handler(request)


@web.middleware
async def server_header_scrub(request: web.Request, handler):
    """Replace the default ``Server: Python/3.x aiohttp/3.x`` with a version-free value.

    aiohttp re-adds ``SERVER_SOFTWARE`` at write time only when the header is absent, so setting
    it here wins. The point is not cosmetics: the default advertises the exact interpreter and
    framework versions to anyone who can reach the port.
    """
    response = await handler(request)
    response.headers["Server"] = "connectiondoctor"
    return response
