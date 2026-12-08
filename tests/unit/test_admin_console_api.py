"""Phase 5a: the audit, grants and server views, and the delete that has a guard.

Each of these is a read surface over something that must not leak, or a mutation that must not be
able to lock the owner out, so the tests are about what they *refuse* as much as what they return:

* the audit view is read-only over an append-only table and redacts anything credential-shaped, so a
  future change that puts a token in `detail` cannot publish it through a browser page;
* the server view is a whitelist, so a secret added later is invisible until someone decides to show
  it -- a blacklist would fail open;
* delete refuses the last active admin, and measurement rows survive the deletion.
"""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.api.routes_sessions import ROUTES
from src.api.server import create_app
from src.services.clients import ClientRegistry, Conflict, hash_token
from src.services.sessions import Admission, Grant
from src.storage.db import init_db
from src.storage.repository import Repository
from src.state import InstrumentState
from src.storage.writer import Writer


class Store:
    def __init__(self, tmp_path) -> None:
        self.db_path = str(tmp_path / "cd.sqlite3")
        init_db(self.db_path).close()
        self.writer = Writer(self.db_path, flush_interval_ms=10)
        self.writer.start()
        self.repository = Repository(self.db_path)
        self.registry = ClientRegistry(
            self.db_path, bootstrap_admin_sha256=hash_token("bootstrap")
        )
        _, self.admin_token = self.registry.create(
            label="admin", scope="admin", created_by="test"
        )
        _, self.device_token = self.registry.create(
            label="laptop", scope="request", created_by="test"
        )
        self.admission = Admission()
        # Mirrors main.py's wiring. Arming and disarming write `app["state"].admission_state`, and a
        # fixture that omits it fails with KeyError -- which is a fixture telling the truth about a
        # route that would 500 in any process that forgot to wire it.
        self.state = InstrumentState()

    def add_session(self, session_id: int, grant_id: str | None) -> None:
        from src.storage.repository import q_insert_session

        assert self.writer.submit(
            *q_insert_session(
                session_id=session_id,
                client_id=None,
                device_label="laptop",
                modes=["audio"],
                duration_s=60,
                byte_budget=10**9,
                bytes_estimate=10**6,
                remote_addr="192.0.2.10",
                client_version="test",
                grant_id=grant_id,
            )
        )
        assert self.writer.flush(timeout=5.0)

    def close(self) -> None:
        self.writer.stop()
        self.repository.close()
        self.registry.close()


class Sessions:
    """The smallest thing that satisfies `app["sessions"].admission`."""

    def __init__(self, admission: Admission) -> None:
        self.admission = admission


class Settings:
    environment = "test"
    udp_port = 8443
    api_port = 8180
    api_host = "127.0.0.1"
    admit_all = False
    echo_max_hz = 200.0
    echo_queue_max = 2048
    session_byte_budget = 10**9
    session_max_duration_s = 1800
    gap_threshold_ms = 100
    max_rate_hz_media = 50.0
    max_rate_hz_burst = 200.0
    retention_days = 7
    retention_bytes = 5 * 1024**3
    # Secrets that must never appear in the view:
    hmac_secret = "super-secret-value-that-must-not-leak"
    bootstrap_admin_sha256 = "hash-that-must-not-leak"


@pytest.fixture()
async def client(tmp_path):
    store = Store(tmp_path)
    app = create_app(ROUTES)
    app["registry"] = store.registry
    app["state"] = store.state
    app["repository"] = store.repository
    app["sessions"] = Sessions(store.admission)
    app["settings"] = Settings()
    app["build_sha"] = "testsha"
    try:
        async with TestClient(TestServer(app)) as c:
            yield c, store
    finally:
        store.close()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------------------


async def test_the_audit_view_is_newest_first_and_read_only(client) -> None:
    c, store = client
    store.registry.create(label="one", scope="request", created_by="test")
    store.registry.create(label="two", scope="request", created_by="test")

    resp = await c.get("/api/admin/audit", headers=auth(store.admin_token))
    assert resp.status == 200
    body = await resp.json()
    assert body["read_only"] is True
    assert body["audit"], "creating tokens must leave audit rows"
    ids = [row["id"] for row in body["audit"]]
    assert ids == sorted(ids, reverse=True), "newest first"
    assert body["audit"][0]["action"], "an audit row says what happened"


async def test_the_audit_limit_is_clamped(client) -> None:
    """The caller supplies the number; an unbounded LIMIT on a growing table is a memory exhaustion."""
    c, store = client
    resp = await c.get("/api/admin/audit?limit=100000", headers=auth(store.admin_token))
    assert resp.status == 200
    assert (await resp.json())["limit"] == 500


async def test_a_credential_shaped_detail_is_redacted(client) -> None:
    """An audit screen is exactly where a leaked token would sit unnoticed."""
    c, store = client
    from src.storage.repository import q_insert_audit

    assert store.writer.submit(
        *q_insert_audit(
            actor="test",
            actor_kind="admin",
            action="client.create",
            target="laptop",
            detail={"token": "plaintext-that-must-not-leak", "label": "laptop"},
            src_ip="192.0.2.10",
            outcome="ok",
        )
    )
    assert store.writer.flush(timeout=5.0)

    body = await (await c.get("/api/admin/audit", headers=auth(store.admin_token))).json()
    text = json.dumps(body)
    assert "plaintext-that-must-not-leak" not in text
    row = next(r for r in body["audit"] if r["target"] == "laptop")
    assert row["detail"]["token"] == "[redacted]"
    assert row["detail"]["label"] == "laptop", "redaction must not destroy the rest of the row"


async def test_the_audit_view_has_no_write_route() -> None:
    """Read-only is a property of the route table, not of a comment."""
    writes = [
        (method, path) for method, path, _ in ROUTES
        if path.startswith("/api/admin/audit") and method != "GET"
    ]
    assert writes == []


# ---------------------------------------------------------------------------------------
# Grants
# ---------------------------------------------------------------------------------------


async def test_grants_reports_closed_with_no_active_grant(client) -> None:
    c, store = client
    body = await (await c.get("/api/admin/grants", headers=auth(store.admin_token))).json()
    assert body["active"] is None
    assert body["admission_state"] == "closed"


async def test_grants_history_comes_from_what_the_grant_actually_produced(client) -> None:
    c, store = client
    store.admission.grant = Grant(
        grant_id="g-live", ttl_s=600, max_sessions=2, byte_budget=10**9,
        allowed_modes=("audio",), allowed_devices=(), created_by="operator",
    )
    store.add_session(1, "g-live")
    store.add_session(2, "g-live")

    body = await (await c.get("/api/admin/grants", headers=auth(store.admin_token))).json()
    assert body["active"]["grant_id"] == "g-live"
    entry = next(item for item in body["history"] if item["grant_id"] == "g-live")
    assert entry["sessions"] == 2, "history is measured, not assumed"
    assert entry["first_started_at"] is not None


async def test_a_grant_with_no_sessions_says_zero_rather_than_disappearing(client) -> None:
    """Absence and "produced nothing" are different statements."""
    c, store = client
    store.admission.grant = Grant(
        grant_id="g-unused", ttl_s=600, max_sessions=2, byte_budget=10**9,
        allowed_modes=("audio",), allowed_devices=(), created_by="operator",
    )
    body = await (await c.get("/api/admin/grants", headers=auth(store.admin_token))).json()
    entry = next(item for item in body["history"] if item["grant_id"] == "g-unused")
    assert entry["sessions"] == 0


# ---------------------------------------------------------------------------------------
# Server view
# ---------------------------------------------------------------------------------------


async def test_the_server_view_never_contains_a_secret(client) -> None:
    """A whitelist fails closed. A blacklist fails open the moment a setting is added."""
    c, store = client
    resp = await c.get("/api/admin/server", headers=auth(store.admin_token))
    assert resp.status == 200
    text = await resp.text()
    assert "super-secret-value-that-must-not-leak" not in text
    assert "hash-that-must-not-leak" not in text
    assert "hmac" not in text.lower()


async def test_the_server_view_reports_modes_and_which_never_auto_approve(client) -> None:
    c, store = client
    body = await (await c.get("/api/admin/server", headers=auth(store.admin_token))).json()
    names = {mode["name"] for mode in body["modes"]}
    assert {"audio", "soak", "video"} <= names
    never = {mode["name"] for mode in body["modes"] if mode["never_auto_approve"]}
    assert "load" in never, "load must never auto-approve (plan D5)"
    assert body["settings"]["udp_port"] == 8443
    assert body["build_sha"] == "testsha"


# ---------------------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------------------


async def test_deleting_a_device_token_keeps_the_measurement_rows(client) -> None:
    """Evidence outlives the credential that produced it."""
    c, store = client
    store.add_session(77, "g-old")
    device_id = next(
        row["id"] for row in store.registry.list() if row["label"] == "laptop"
    )

    resp = await c.delete(f"/api/admin/clients/{device_id}", headers=auth(store.admin_token))
    assert resp.status == 200
    assert (await resp.json())["deleted"] is True
    assert store.repository.counts()["sessions"] == 1


async def test_deleting_the_last_admin_is_refused(client) -> None:
    """The only thing between a mistake and a permanent lockout."""
    c, store = client
    admin_id = next(row["id"] for row in store.registry.list() if row["label"] == "admin")
    resp = await c.delete(f"/api/admin/clients/{admin_id}", headers=auth(store.admin_token))
    assert resp.status == 409
    body = await resp.json()
    assert body["code"]
    assert store.repository.counts()["clients"] == 2, "nothing was deleted"


async def test_the_refused_delete_is_recorded_in_the_audit_trail(client) -> None:
    """A refusal is an event. The row exists before the response, so it cannot be lost."""
    c, store = client
    admin_id = next(row["id"] for row in store.registry.list() if row["label"] == "admin")
    await c.delete(f"/api/admin/clients/{admin_id}", headers=auth(store.admin_token))

    body = await (await c.get("/api/admin/audit", headers=auth(store.admin_token))).json()
    denied = [row for row in body["audit"] if row["outcome"] == "denied"]
    assert denied, "a refused destructive action must leave a trace"
    assert denied[0]["action"] == "client.delete"


def test_the_registry_raises_conflict_not_a_bare_exception(tmp_path) -> None:
    """The route maps RegistryError; a bare Exception would surface as a 500."""
    db_path = str(tmp_path / "cd2.sqlite3")
    init_db(db_path).close()
    registry = ClientRegistry(db_path, bootstrap_admin_sha256=hash_token("bootstrap"))
    try:
        _, _ = registry.create(label="only", scope="admin", created_by="test")
        client_id = registry.list()[0]["id"]
        with pytest.raises(Conflict):
            registry.delete(client_id, actor="test")
    finally:
        registry.close()


def test_the_real_app_wires_the_settings_key_the_console_needs() -> None:
    """The test harness injected `app["settings"]`, so a missing wiring in main.py was invisible.

    This asserts the wiring where it actually happens, by reading the source that builds the app.
    A test that supplies the key itself cannot catch the app forgetting to supply it.
    """
    import pathlib

    source = pathlib.Path("src/main.py").read_text(encoding="utf-8")
    assert 'app["settings"] = settings' in source, (
        "main.py must publish settings for /api/admin/server; without it the route answers 500"
    )
    routes = pathlib.Path("src/api/routes_sessions.py").read_text(encoding="utf-8")
    assert 'request.app["settings"]' in routes


async def test_arming_from_the_page_opens_the_window_the_page_promises(client) -> None:
    """The whole point of the panel: a request shaped exactly as `console.js` builds it must arm.

    This is the end-to-end check for the website route -- the payload the form sends, the response the
    form reads, and the state an operator then sees on the same page.
    """
    c, store = client
    # Exactly the body console.js sends.
    body = {
        "allowed_modes": ["audio", "video", "soak"],
        "ttl_s": 3600,
        "max_sessions": 4,
        "byte_budget": 500000000,
    }
    resp = await c.post("/api/admin/arm", headers=auth(store.admin_token), json=body)
    assert resp.status == 200, await resp.text()
    granted = await resp.json()
    assert granted["state"] == "armed"
    # The fields the panel prints back to the operator.
    assert granted["grant"]["grant_id"]
    assert granted["grant"]["ttl_s"] == 3600
    assert sorted(granted["grant"]["allowed_modes"]) == ["audio", "soak", "video"]

    overview = await (await c.get("/api/admin/status", headers=auth(store.admin_token))).json()
    assert overview["state"] == "armed", "the page must show the window it just opened"
    assert overview["grant"]["max_sessions"] == 4

    disarmed = await c.post("/api/admin/disarm", headers=auth(store.admin_token), json={})
    assert disarmed.status == 200
    after = await (await c.get("/api/admin/status", headers=auth(store.admin_token))).json()
    assert after["state"] == "closed"


async def test_arming_from_the_page_cannot_open_a_window_with_an_unknown_mode(client) -> None:
    """A typo in the form must not arm a window that silently measures nothing."""
    c, store = client
    resp = await c.post("/api/admin/arm", headers=auth(store.admin_token),
                        json={"allowed_modes": ["audio", "nonsense"]})
    assert resp.status == 400
    assert (await resp.json())["code"] == "unknown_mode"
