"""Phase 5a console shell: safe to serve unauthenticated, because it carries no data.

The console cannot require a Bearer header to *load* -- a browser navigating to a page cannot send one,
and the plan cut cookies and logins. So the shell is public and inert, and every value is fetched by
`console.js` with a token the operator pastes in.

That trade is only safe if three things hold, and this file asserts all three:

1. the shell contains **no data** -- no session id, no token, no state rendered server-side;
2. it contains **no inline script or style**, because the CSP forbids both and a violation would
   silently produce a page that looks fine and does nothing;
3. the script that does the fetching sends the token as a header, never in a URL where it would land
   in a proxy log or a Referer.
"""

from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.api.pages import CONSOLE_HTML
from src.api.server import create_app


@pytest.fixture()
async def client():
    async with TestClient(TestServer(create_app())) as c:
        yield c


async def test_the_console_shell_is_served(client) -> None:
    resp = await client.get("/console")
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/html")
    body = await resp.text()
    assert "admin console" in body


async def test_the_console_shell_has_no_inline_script_or_style() -> None:
    """The CSP has no `unsafe-inline`, so an inline block would be blocked and fail silently."""
    assert "<script>" not in CONSOLE_HTML
    assert "<script src=\"/static/console.js\"></script>" in CONSOLE_HTML
    assert "style=\"" not in CONSOLE_HTML
    assert "<style" not in CONSOLE_HTML


async def test_the_console_shell_carries_no_data(client) -> None:
    """A public page that leaked state would make the whole unauthenticated trade unsafe."""
    resp = await client.get("/console")
    body = await resp.text()
    for forbidden in ("session_id", "Bearer", "token=", "grant_id"):
        assert forbidden not in body, f"the shell must not contain {forbidden!r}"


async def test_the_console_script_is_served_as_javascript(client) -> None:
    resp = await client.get("/static/console.js")
    assert resp.status == 200
    assert "javascript" in resp.headers["Content-Type"]
    text = await resp.text()
    assert "Authorization" in text, "the token must travel as a header, not a query parameter"
    assert "Bearer ' + token()" in text


async def test_the_console_script_has_no_third_party_origins(client) -> None:
    """A console that loads anything external would leak the fact and timing of admin actions."""
    text = await (await client.get("/static/console.js")).text()
    for scheme in ("http://", "https://", "//cdn", "ws://"):
        assert scheme not in text, f"unexpected external reference {scheme!r}"


async def test_the_console_css_is_served(client) -> None:
    resp = await client.get("/static/console.css")
    assert resp.status == 200
    assert "css" in resp.headers["Content-Type"]


async def test_the_console_script_renders_unobserved_rather_than_zero(client) -> None:
    """The UI rule from the brief: a value the server did not report is `unobserved`, never 0."""
    text = await (await client.get("/static/console.js")).text()
    assert "unobserved" in text
    assert "=== null || text === undefined" in text


async def test_static_traversal_is_still_refused(client) -> None:
    resp = await client.get("/static/..%2Fconsole.js")
    assert resp.status == 404


async def test_the_dashboard_never_paints_a_tick_for_an_unmeasured_mode(client) -> None:
    """The gate's words: `not measured` for off modes. A zero would read as a clean measurement."""
    text = await (await client.get("/static/console.js")).text()
    assert "'not measured'" in text
    assert "card.measured ? 'measured' : 'not measured'" in text
    assert "not-measured" in text, "unmeasured cards must be styled differently, not merely labelled"


async def test_the_shell_has_a_dashboard_host(client) -> None:
    body = await (await client.get("/console")).text()
    assert 'id="dashboard"' in body
    assert 'id="sessions"' in body
    assert "never a tick and never a zero" in body
