"""Phase 1 gate: the credential registry behaves like a credential registry.

The tests that matter most are the negative ones: an unknown token and a revoked token must be
*indistinguishable*, the last admin must not be revocable, and no plaintext token may ever reach the
database, an audit row, or a log line.
"""

from __future__ import annotations

import sqlite3

import pytest

from src.services.clients import (
    ClientRegistry,
    Conflict,
    NotFound,
    hash_token,
    new_token,
)
from src.storage.db import init_db


@pytest.fixture()
def registry(tmp_path) -> ClientRegistry:
    path = str(tmp_path / "cd.sqlite3")
    init_db(path).close()
    reg = ClientRegistry(path, bootstrap_admin_sha256=hash_token("break-glass-token"))
    yield reg
    reg.close()


def test_create_returns_the_token_once_and_stores_only_a_hash(
    registry: ClientRegistry, tmp_path
) -> None:
    client_id, token = registry.create(
        label="owner-laptop", scope="request", created_by="admin"
    )
    assert client_id > 0
    assert len(token) >= 32

    db = sqlite3.connect(str(tmp_path / "cd.sqlite3"))
    try:
        stored = db.execute("SELECT token_sha256 FROM clients WHERE id = ?", (client_id,)).fetchone()
        everything = " ".join(
            str(v) for row in db.execute("SELECT * FROM clients") for v in row
        )
        audit = " ".join(str(v) for row in db.execute("SELECT * FROM admin_audit") for v in row)
    finally:
        db.close()

    assert stored[0] == hash_token(token)
    assert token not in everything, "the plaintext token must never be stored"
    assert token not in audit, "the plaintext token must never be audited"


def test_authenticate_resolves_scope_and_label(registry: ClientRegistry) -> None:
    _, device = registry.create(label="laptop", scope="request", created_by="admin")
    _, admin = registry.create(label="owner", scope="admin", created_by="admin")

    auth = registry.authenticate(device)
    assert auth is not None and auth.label == "laptop" and auth.scope == "request"
    assert not auth.is_admin

    auth_admin = registry.authenticate(admin)
    assert auth_admin is not None and auth_admin.is_admin


def test_unknown_and_revoked_tokens_are_indistinguishable(registry: ClientRegistry) -> None:
    client_id, token = registry.create(label="old", scope="request", created_by="admin")
    registry.revoke(client_id, actor="admin")

    assert registry.authenticate(token) is None
    assert registry.authenticate(new_token()) is None
    assert registry.authenticate("") is None
    assert registry.authenticate(None) is None


def test_duplicate_label_is_a_conflict(registry: ClientRegistry) -> None:
    registry.create(label="laptop", scope="request", created_by="admin")
    with pytest.raises(Conflict):
        registry.create(label="laptop", scope="request", created_by="admin")


def test_unknown_scope_is_refused(registry: ClientRegistry) -> None:
    from src.services.clients import RegistryError

    with pytest.raises(RegistryError, match="scope"):
        registry.create(label="x", scope="root", created_by="admin")


def test_last_admin_cannot_be_revoked(registry: ClientRegistry) -> None:
    only_admin_id, _ = registry.create(label="owner", scope="admin", created_by="admin")
    with pytest.raises(Conflict, match="last active admin"):
        registry.revoke(only_admin_id, actor="owner")
    assert registry.active_admin_count() == 1


def test_last_admin_can_be_rotated_atomically(registry: ClientRegistry) -> None:
    """A single-admin deployment must not be locked out of changing its credential."""
    admin_id, old_token = registry.create(label="owner", scope="admin", created_by="admin")
    new = registry.rotate(admin_id, actor="owner")
    assert new != old_token
    assert registry.authenticate(old_token) is None
    auth = registry.authenticate(new)
    assert auth is not None and auth.is_admin
    assert registry.active_admin_count() == 1


def test_two_admins_allow_revoking_one(registry: ClientRegistry) -> None:
    first, first_token = registry.create(label="owner", scope="admin", created_by="owner")
    registry.create(label="backup", scope="admin", created_by="owner")
    registry.revoke(first, actor="backup")
    assert registry.authenticate(first_token) is None
    assert registry.active_admin_count() == 1


def test_bootstrap_works_only_while_no_admin_exists(registry: ClientRegistry) -> None:
    """Break-glass is the first-run and PVC-restore path; it must close behind itself."""
    auth = registry.authenticate("break-glass-token")
    assert auth is not None
    assert auth.mode == "bootstrap"
    assert auth.is_admin

    registry.create(label="owner", scope="admin", created_by="bootstrap")
    assert registry.authenticate("break-glass-token") is None


def test_bootstrap_refusal_is_audited(registry: ClientRegistry, tmp_path) -> None:
    registry.create(label="owner", scope="admin", created_by="bootstrap")
    assert registry.authenticate("break-glass-token") is None

    db = sqlite3.connect(str(tmp_path / "cd.sqlite3"))
    try:
        rows = db.execute(
            "SELECT action, outcome FROM admin_audit WHERE actor = 'bootstrap'"
        ).fetchall()
    finally:
        db.close()
    assert ("auth.bootstrap", "denied") in rows


def test_audit_row_exists_even_when_the_mutation_fails(
    registry: ClientRegistry, tmp_path
) -> None:
    """Write-ahead: the record of the attempt survives a failing insert."""
    registry.create(label="dup", scope="request", created_by="admin")
    with pytest.raises(Conflict):
        registry.create(label="dup", scope="request", created_by="admin")

    db = sqlite3.connect(str(tmp_path / "cd.sqlite3"))
    try:
        outcomes = [
            row[0]
            for row in db.execute(
                "SELECT outcome FROM admin_audit WHERE action = 'client.create'"
            )
        ]
    finally:
        db.close()
    assert "ok" in outcomes and "failed" in outcomes


def test_revoked_and_deleted_clients_do_not_appear_active(
    registry: ClientRegistry,
) -> None:
    client_id, _ = registry.create(label="laptop", scope="request", created_by="admin")
    registry.revoke(client_id, actor="admin")
    assert registry.get(client_id)["status"] == "revoked"
    registry.delete(client_id, actor="admin")
    with pytest.raises(NotFound):
        registry.get(client_id)


def test_audit_is_append_only_through_the_registry(tmp_path) -> None:
    path = str(tmp_path / "cd.sqlite3")
    init_db(path).close()
    reg = ClientRegistry(path)
    try:
        reg.audit(actor="op", action="test.event")
        conn = sqlite3.connect(path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM admin_audit")
        finally:
            conn.close()
    finally:
        reg.close()


def test_tokens_are_unique(registry: ClientRegistry) -> None:
    tokens = {registry.create(label=f"c{i}", scope="request", created_by="a")[1] for i in range(20)}
    assert len(tokens) == 20


def test_touch_records_last_seen(registry: ClientRegistry) -> None:
    client_id, token = registry.create(label="laptop", scope="request", created_by="admin")
    registry.authenticate(token)
    row = registry.get(client_id)
    assert row["last_seen_at"] is not None
