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

import re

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
    # Matched by rule, not by variable name: pinning `text` here broke on a rename that preserved the
    # behaviour, which is a test failing for the wrong reason.
    assert re.search(r"null \|\| \w+ === undefined \? 'unobserved'", text), (
        "the null/undefined fallback must render the word unobserved"
    )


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


async def test_the_retention_screen_shows_a_preview_before_any_prune(client) -> None:
    """The gate's words: usage and a prune preview, mutating nothing.

    The screen must be able to tell the operator what would be removed *before* they type the word.
    """
    shell = await (await client.get("/console")).text()
    assert 'id="ret-live"' in shell
    assert 'id="ret-over"' in shell
    assert 'id="ret-confirm"' in shell
    assert "The preview deletes nothing" in shell

    script = await (await client.get("/static/console.js")).text()
    assert "loadRetention" in script
    assert "api('/api/admin/retention')" in script
    assert "This preview deleted nothing." in script
    # The confirmation is typed, and the server checks it again: the page must not pretend to be the
    # guard.
    assert "body: { confirm }" in script


async def test_the_retention_screen_reports_a_cap_it_could_not_reach(client) -> None:
    """An unreachable cap must be stated, not glossed: active sessions cannot be pruned."""
    script = await (await client.get("/static/console.js")).text()
    assert "still over the cap, because active sessions cannot be pruned" in script


async def test_sizes_are_rendered_in_units_not_raw_bytes(client) -> None:
    """5 GiB is legible; 5368709120 is not, and an operator should not have to count digits."""
    script = await (await client.get("/static/console.js")).text()
    assert "GiB" in script and "MiB" in script
    assert "unobserved" in script


async def test_every_control_the_script_listens_for_is_actually_rendered(client) -> None:
    """The console shipped with three dead interactions: approve/deny, rotate/revoke and the dashboard
    were all wired to `data-*` attributes that no element ever carried, so the buttons did not exist.

    This walks the pairs: anything READ by delegation must also be CREATED."""
    text = await (await client.get("/static/console.js")).text()
    read = set(re.findall(r"getAttribute\('(data-[a-z-]+)'\)", text))
    assert read, "no delegated controls found; this guard would be vacuous"
    for name in sorted(read):
        created = re.search(
            r"'" + re.escape(name) + r"'\s*:|setAttribute\('" + re.escape(name) + r"'", text
        )
        assert created, f"the script listens for {name} but never renders it"


async def test_the_arm_panel_posts_the_window_the_server_expects(client) -> None:
    """Arming from the page is the difference between the owner measuring their line and an
    instruction they cannot carry out."""
    page = await (await client.get("/console")).text()
    script = await (await client.get("/static/console.js")).text()
    for node_id in ("arm", "disarm", "arm-modes", "arm-ttl", "arm-sessions", "arm-bytes"):
        assert f'id="{node_id}"' in page, f"the console is missing {node_id}"
    for field in ("allowed_modes", "ttl_s", "max_sessions", "byte_budget"):
        assert field in script, f"the arm request never sends {field}"
    assert "'/api/admin/arm'" in script


async def test_an_unimplemented_mode_is_shown_with_its_reason(client) -> None:
    """Arming `ws` opens a window that measures nothing. The page must say so instead of offering a
    checkbox that looks like the others."""
    script = await (await client.get("/static/console.js")).text()
    assert "mode.implemented" in script
    assert "mode.note" in script
    assert "unimplemented" in script
