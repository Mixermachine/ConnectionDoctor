"""Per-device credential registry (plan §4.10).

Three properties the rest of the system relies on:

* **Tokens are only ever stored as SHA-256.** The plaintext exists exactly once, in one
  ``Cache-Control: no-store`` response. Reading the SQLite file, or the Kubernetes Secret, yields
  nothing usable.
* **Two authorities.** ``scope='request'`` can ask for a session; ``scope='admin'`` can arm, approve,
  deny and kill. A device token cannot arm, and an admin token is not a measurement credential.
* **Write-ahead audit.** The audit row is committed *before* the mutation, so a crash between the
  write and the HTTP response cannot lose the record of an action that already happened.

The last-admin guard is here rather than in the HTTP layer because a console is not the only caller:
``src/cli.py`` uses the same registry, and a rule enforced in one caller is not a rule.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable

from config.settings import ALL_MODES
from src.storage.db import connect

log = logging.getLogger("connectiondoctor.clients")

SCOPE_REQUEST = "request"
SCOPE_ADMIN = "admin"
VALID_SCOPES = (SCOPE_REQUEST, SCOPE_ADMIN)

TOKEN_BYTES = 32


class RegistryError(RuntimeError):
    """Base class for registry refusals.

    `code` exists because the routes map this straight onto a JSON error body. It did not, and
    `revoke`/`delete` therefore raised AttributeError while formatting the refusal: the last-admin
    guard answered **500 instead of 409**, which looks like a broken server rather than a refusal the
    operator should understand. A guard that cannot report itself is not a guard.
    """

    status = 400
    code = "registry_error"


class NotFound(RegistryError):
    status = 404
    code = "not_found"


class Conflict(RegistryError):
    status = 409
    code = "conflict"


class Unauthorized(RegistryError):
    status = 401


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


@dataclass(frozen=True, slots=True)
class Auth:
    """The result of a successful authentication."""

    client_id: int
    label: str
    scope: str
    mode: str = "token"  # 'token' | 'bootstrap'

    @property
    def is_admin(self) -> bool:
        return self.scope == SCOPE_ADMIN


class ClientRegistry:
    def __init__(self, db_path: str, *, bootstrap_admin_sha256: str = "") -> None:
        self._db_path = db_path
        self._bootstrap_sha256 = (bootstrap_admin_sha256 or "").lower()
        # Autocommit connection: an audit row must be durable before the caller responds.
        self._conn = connect(db_path)
        self._conn.isolation_level = None

    def close(self) -> None:
        self._conn.close()

    # -- audit -----------------------------------------------------------------
    def audit_external(
        self,
        *,
        actor: str,
        action: str,
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        src_ip: str | None = None,
        outcome: str = "ok",
    ) -> None:
        """Record an action taken outside this registry, such as a retention prune.

        A separate entry point so callers cannot pass `actor_kind` and quietly claim to be the
        bootstrap, and so the append-only property is enforced in one place.
        """
        self._audit(
            actor=actor,
            actor_kind="admin",
            action=action,
            target=target,
            detail=detail,
            src_ip=src_ip,
            outcome=outcome,
        )

    def _audit(
        self,
        *,
        actor: str,
        actor_kind: str,
        action: str,
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        src_ip: str | None = None,
        user_agent: str | None = None,
        outcome: str = "ok",
    ) -> None:
        now = time.time()
        self._conn.execute(
            "INSERT INTO admin_audit (ts, ts_iso, actor, actor_kind, action, target, detail,"
            " src_ip, user_agent, outcome) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                now,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                actor,
                actor_kind,
                action,
                target,
                json.dumps(detail, sort_keys=True) if detail else None,
                src_ip,
                (user_agent or "")[:300] or None,
                outcome,
            ),
        )

    def audit(
        self,
        *,
        actor: str,
        action: str,
        actor_kind: str = "system",
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        src_ip: str | None = None,
        user_agent: str | None = None,
        outcome: str = "ok",
    ) -> None:
        """Public append-only audit entry, for callers that mutate state elsewhere."""
        self._audit(
            actor=actor,
            actor_kind=actor_kind,
            action=action,
            target=target,
            detail=detail,
            src_ip=src_ip,
            user_agent=user_agent,
            outcome=outcome,
        )

    # -- authentication --------------------------------------------------------
    def authenticate(self, token: str | None) -> Auth | None:
        """Resolve a bearer token, or return ``None``. Never reveals *why* it failed."""
        if not token:
            return None
        token = token.strip()
        if not token:
            return None

        digest = hash_token(token)
        row = self._conn.execute(
            "SELECT id, label, scope, token_sha256 FROM clients"
            " WHERE token_sha256 = ? AND status = 'active'",
            (digest,),
        ).fetchone()

        if row is not None:
            # Constant-time confirmation over the hash: the lookup already narrows to one row,
            # but the comparison itself should not be a plain ==.
            if hmac.compare_digest(row["token_sha256"], digest):
                self._touch(row["id"])
                return Auth(client_id=row["id"], label=row["label"], scope=row["scope"])

        if self._bootstrap_sha256 and hmac.compare_digest(
            hash_token(token), self._bootstrap_sha256
        ):
            # Break-glass, valid only while no admin token exists at all. That is the first-run
            # path and the recovery path after the PVC is restored.
            if self.active_admin_count() == 0:
                self._audit(
                    actor="bootstrap",
                    actor_kind="bootstrap",
                    action="auth.bootstrap",
                    outcome="ok",
                )
                return Auth(client_id=0, label="bootstrap", scope=SCOPE_ADMIN, mode="bootstrap")
            self._audit(
                actor="bootstrap",
                actor_kind="bootstrap",
                action="auth.bootstrap",
                outcome="denied",
                detail={"reason": "an active admin token exists"},
            )
        return None

    def _touch(self, client_id: int, src_ip: str | None = None) -> None:
        self._conn.execute(
            "UPDATE clients SET last_seen_at = ?, last_seen_ip = COALESCE(?, last_seen_ip)"
            " WHERE id = ?",
            (time.time(), src_ip, client_id),
        )

    def touch(self, client_id: int, src_ip: str | None = None) -> None:
        if client_id:
            self._touch(client_id, src_ip)

    def active_admin_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM clients WHERE scope = 'admin' AND status = 'active'"
        ).fetchone()
        return int(row["n"])

    # -- lifecycle -------------------------------------------------------------
    def create(
        self,
        *,
        label: str,
        scope: str,
        created_by: str,
        allowed_modes: Iterable[str] | None = None,
        byte_budget: int | None = None,
        notes: str | None = None,
        src_ip: str | None = None,
    ) -> tuple[int, str]:
        label = (label or "").strip()
        if not label:
            raise RegistryError("label is required")
        if scope not in VALID_SCOPES:
            raise RegistryError(f"scope must be one of {VALID_SCOPES}")
        modes = sorted(set(allowed_modes)) if allowed_modes else None
        if modes:
            unknown = [m for m in modes if m not in ALL_MODES]
            if unknown:
                raise RegistryError(f"unknown modes: {unknown}")

        token = new_token()
        digest = hash_token(token)
        # Audit first: the record of the intent must survive even if the insert then fails.
        self._audit(
            actor=created_by,
            actor_kind="admin" if created_by != "bootstrap" else "bootstrap",
            action="client.create",
            target=label,
            detail={"scope": scope, "allowed_modes": modes, "byte_budget": byte_budget},
            src_ip=src_ip,
        )
        try:
            cur = self._conn.execute(
                "INSERT INTO clients (label, scope, token_sha256, status, created_at, created_by,"
                " allowed_modes, byte_budget, notes) VALUES (?,?,?,'active',?,?,?,?,?)",
                (
                    label,
                    scope,
                    digest,
                    time.time(),
                    created_by,
                    json.dumps(modes) if modes else None,
                    byte_budget,
                    notes,
                ),
            )
        except sqlite3.IntegrityError as exc:
            self._audit(
                actor=created_by,
                actor_kind="admin",
                action="client.create",
                target=label,
                outcome="failed",
                detail={"error": str(exc)},
                src_ip=src_ip,
            )
            raise Conflict(f"a client labelled {label!r} already exists") from None
        log.info("registered client %r (scope=%s)", label, scope)
        return int(cur.lastrowid), token

    def rotate(self, client_id: int, *, actor: str, src_ip: str | None = None) -> str:
        """Replace a client's token in one transaction. Allowed even for the last admin.

        Revocation of the last admin is refused (see ``revoke``) because it is a lockout; rotation
        is the supported way to change a single-admin deployment's credential.
        """
        row = self._require(client_id)
        token = new_token()
        digest = hash_token(token)
        self._audit(
            actor=actor,
            actor_kind="admin",
            action="client.rotate",
            target=row["label"],
            detail={"client_id": client_id, "scope": row["scope"]},
            src_ip=src_ip,
        )
        with self._conn:
            self._conn.execute(
                "UPDATE clients SET token_sha256 = ?, status = 'active', revoked_at = NULL"
                " WHERE id = ?",
                (digest, client_id),
            )
        return token

    def revoke(
        self,
        client_id: int,
        *,
        actor: str,
        reason: str | None = None,
        src_ip: str | None = None,
    ) -> None:
        row = self._require(client_id)
        if row["status"] == "revoked":
            return
        if row["scope"] == SCOPE_ADMIN and self.active_admin_count() <= 1:
            self._audit(
                actor=actor,
                actor_kind="admin",
                action="client.revoke",
                target=row["label"],
                detail={"client_id": client_id, "reason": "last-admin guard"},
                src_ip=src_ip,
                outcome="denied",
            )
            raise Conflict(
                "refusing to revoke the last active admin token; create a successor or rotate it "
                "instead"
            )
        self._audit(
            actor=actor,
            actor_kind="admin",
            action="client.revoke",
            target=row["label"],
            detail={"client_id": client_id, "scope": row["scope"], "reason": reason},
            src_ip=src_ip,
        )
        self._conn.execute(
            "UPDATE clients SET status = 'revoked', revoked_at = ? WHERE id = ?",
            (time.time(), client_id),
        )

    def delete(self, client_id: int, *, actor: str, src_ip: str | None = None) -> None:
        row = self._require(client_id)
        if row["scope"] == SCOPE_ADMIN and row["status"] == "active" and self.active_admin_count() <= 1:
            self._audit(
                actor=actor,
                actor_kind="admin",
                action="client.delete",
                target=row["label"],
                outcome="denied",
                detail={"reason": "last-admin guard"},
                src_ip=src_ip,
            )
            raise Conflict("refusing to delete the last active admin token")
        self._audit(
            actor=actor,
            actor_kind="admin",
            action="client.delete",
            target=row["label"],
            detail={"client_id": client_id},
            src_ip=src_ip,
        )
        # Sessions reference clients with ON DELETE SET NULL, so measurement rows survive.
        self._conn.execute("DELETE FROM clients WHERE id = ?", (client_id,))

    def get(self, client_id: int) -> sqlite3.Row:
        return self._require(client_id)

    def list(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT id, label, scope, status, created_at, created_by, revoked_at, last_seen_at,"
            " last_seen_ip, allowed_modes, byte_budget, notes FROM clients ORDER BY created_at"
        ).fetchall()

    def _require(self, client_id: int) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
        if row is None:
            raise NotFound(f"client {client_id} not found")
        return row

    # -- first-run -------------------------------------------------------------
    def needs_bootstrap(self) -> bool:
        """True when no admin token exists yet (the break-glass window is open)."""
        return self.active_admin_count() == 0
