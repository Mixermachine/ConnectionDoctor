"""Phase 5a gate: a device token is refused on EVERY admin path, not just the one we remembered.

The plan's gate says "a device token gets 403 on every `/api/admin/*` path". That was tested for
`arm` alone. A route added later without the admin decorator would be an escalation that no test
noticed, so this walks the route table itself: a new admin route is covered the moment it is
registered, and cannot be added unguarded without failing here.

The distinctions matter and are asserted separately:

* **401** means "I do not know you" -- no token, or a token that is not in the registry.
* **403** means "I know you, and you may not" -- a valid device token, which must never be able to
  arm, approve, deny, kill, rotate or revoke (plan §12, two authorities).
"""

from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.api.routes_sessions import ROUTES
from src.api.server import create_app
from src.services.clients import ClientRegistry, hash_token

# A plausible value for every path parameter the admin surface takes.
PARAMS = {"session_id": "1", "client_id": "1", "request_id": "1", "name": "x"}


def admin_routes() -> list[tuple[str, str]]:
    return [(method, path) for method, path, _ in ROUTES if path.startswith("/api/admin/")]


@pytest.fixture()
async def client(tmp_path):
    db_path = str(tmp_path / "cd.sqlite3")
    from src.storage.db import init_db

    init_db(db_path).close()
    registry = ClientRegistry(db_path, bootstrap_admin_sha256=hash_token("bootstrap"))
    _, device_token = registry.create(label="laptop", scope="request", created_by="test")
    app = create_app(ROUTES)
    app["registry"] = registry
    try:
        async with TestClient(TestServer(app)) as c:
            yield c, device_token
    finally:
        registry.close()


def url_for(path: str) -> str:
    out = path
    for key, value in PARAMS.items():
        out = out.replace("{" + key + "}", value)
    return out


def test_the_route_table_has_admin_routes_to_guard() -> None:
    """If this ever returns nothing, the parametrised tests below silently pass."""
    assert len(admin_routes()) >= 12, admin_routes()


@pytest.mark.parametrize("method,path", admin_routes())
async def test_a_device_token_is_refused_on_every_admin_route(client, method, path) -> None:
    c, device_token = client
    resp = await c.request(
        method, url_for(path), headers={"Authorization": f"Bearer {device_token}"}, json={}
    )
    assert resp.status == 403, f"{method} {path} let a device token through with {resp.status}"
    # JSON with a code, not text/plain: a caller must be able to branch on the refusal without
    # parsing prose. This was text/plain and the docstring claimed the shape was uniform.
    body = await resp.json()
    assert body.get("code") == "insufficient_scope", body


@pytest.mark.parametrize("method,path", admin_routes())
async def test_no_token_is_unauthenticated_on_every_admin_route(client, method, path) -> None:
    c, _ = client
    resp = await c.request(method, url_for(path), json={})
    assert resp.status == 401, f"{method} {path} answered {resp.status} without a token"


@pytest.mark.parametrize("method,path", admin_routes())
async def test_a_bogus_token_is_unauthenticated_on_every_admin_route(client, method, path) -> None:
    c, _ = client
    resp = await c.request(
        method, url_for(path), headers={"Authorization": "Bearer not-a-real-token"}, json={}
    )
    assert resp.status == 401, f"{method} {path} answered {resp.status} for an unknown token"


@pytest.mark.parametrize("method,path", admin_routes())
async def test_a_revoked_admin_token_is_unauthenticated(client, method, path) -> None:
    """Revocation must take effect on the next request, not at the next restart."""
    c, _ = client
    registry = c.server.app["registry"]
    # Two admins: the last-admin guard must refuse to revoke the only one, so a single admin cannot
    # be used to test revocation at all.
    _, keep = registry.create(label="admin-keep", scope="admin", created_by="test")
    _, admin_token = registry.create(label="admin-gone", scope="admin", created_by="test")
    rows = registry.list()
    admin_id = next(r["id"] for r in rows if r["label"] == "admin-gone")
    registry.revoke(admin_id, actor="test")

    resp = await c.request(
        method, url_for(path), headers={"Authorization": f"Bearer {admin_token}"}, json={}
    )
    assert resp.status == 401, f"{method} {path} accepted a revoked admin token"
    assert keep


def test_the_last_admin_cannot_be_revoked(client) -> None:
    """The guard is server-side, and it is the only thing preventing a lockout."""
    from src.services.clients import Conflict

    c, _ = client
    registry = c.server.app["registry"]
    _, _token = registry.create(label="only-admin", scope="admin", created_by="test")
    rows = registry.list()
    admin_id = next(r["id"] for r in rows if r["label"] == "only-admin")
    try:
        registry.revoke(admin_id, actor="test")
    except Conflict:
        return
    raise AssertionError("the last active admin token was revoked: the owner would be locked out")
