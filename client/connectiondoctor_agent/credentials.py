"""Where the device token lives, and why it is stored the way it is.

The token is a credential, so three rules apply and each has a test:

* **It is never logged, printed or echoed.** The one moment it is visible is the paste during
  `enroll`; after that it is read from storage and put in an `Authorization` header.
* **The OS keyring is used when available**, because it is protected by the login session. When it is
  not (a bare container, a Windows service account, a locked-down macOS runner), the fallback is a
  file with `0600` on POSIX. On Windows there is no `chmod`; the file lives under the user profile and
  relies on the profile's ACLs, which is stated in the file itself rather than assumed.
* **Verification is explicit.** `enroll` calls `GET /api/me` and fails loudly if the token is not
  accepted, because a token that *looks* stored but is revoked would otherwise surface later as a
  mysterious network fault -- and "revoked device" must never read as "the internet is broken".
"""

from __future__ import annotations

import json
import os
import stat
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVICE_NAME = "connectiondoctor"
USER_AGENT = "ConnectionDoctor-agent/0.1"


class CredentialError(RuntimeError):
    """Raised when a token cannot be stored, loaded or verified."""


@dataclass(slots=True)
class Identity:
    label: str
    scope: str | None = None
    client_id: int | None = None
    allowed_modes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "scope": self.scope,
            "client_id": self.client_id,
            "allowed_modes": list(self.allowed_modes),
        }


def default_config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "connectiondoctor"


def token_path(config_dir: Path | None = None) -> Path:
    return (config_dir or default_config_dir()) / "device-token"


def meta_path(config_dir: Path | None = None) -> Path:
    """Non-secret bookkeeping: which label and which backend hold the token.

    Without this, a token stored in the keyring was unloadable unless the caller already knew the
    label -- `load_token()` said "not enrolled" while the credential was sitting in the keyring. The
    metadata holds no secret, so it is safe to keep next to (or instead of) the token file.
    """
    return (config_dir or default_config_dir()) / "identity.json"


# ---------------------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------------------

def _keyring():
    try:
        import keyring  # optional dependency

        return keyring
    except Exception:  # pragma: no cover - depends on the platform
        return None


def _write_private(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    mode = 0o600 if os.name == "posix" else 0o644
    fd = os.open(tmp, flags, mode)
    try:
        os.write(fd, json.dumps(payload).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "posix":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, path)


def store_token(
    token: str,
    *,
    label: str,
    config_dir: Path | None = None,
    prefer_keyring: bool = True,
) -> str:
    """Persist a token. Returns the backend used, so the caller can tell the user where it went."""
    if not token:
        raise CredentialError("refusing to store an empty token")

    ring = _keyring() if prefer_keyring else None
    if ring is not None:
        try:
            ring.set_password(SERVICE_NAME, label, token)
            _write_private(meta_path(config_dir), {"label": label, "backend": "keyring"})
            return "keyring"
        except Exception:  # pragma: no cover - keyring backends vary wildly
            pass

    # Write through a temporary file with 0600 already applied, then replace: a partially written
    # credential file is worse than none.
    _write_private(token_path(config_dir), {"label": label, "token": token})
    _write_private(meta_path(config_dir), {"label": label, "backend": "file"})
    return "file"


def load_token(*, label: str | None = None, config_dir: Path | None = None) -> tuple[str, str]:
    """Return `(label, token)`. Raises when there is nothing usable rather than returning None."""
    meta: dict[str, Any] = {}
    try:
        meta = json.loads(meta_path(config_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}

    resolved_label = str(meta.get("label") or label or "")
    backend = str(meta.get("backend") or "")

    ring = _keyring()
    if ring is not None and resolved_label and backend in ("", "keyring"):
        try:
            token = ring.get_password(SERVICE_NAME, resolved_label)
            if token:
                return resolved_label, token
        except Exception:  # pragma: no cover
            pass

    path = token_path(config_dir)
    if not path.exists():
        raise CredentialError(
            f"not enrolled: no token at {path}. Run: connectiondoctor-agent enroll --server <url> "
            "--label <label>"
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CredentialError(f"token file at {path} is corrupt: {exc}") from exc
    token = str(payload.get("token") or "")
    stored_label = str(payload.get("label") or resolved_label or label or "")
    if not token:
        raise CredentialError(f"token file at {path} holds no token")
    return stored_label, token


def token_file_is_private(config_dir: Path | None = None) -> bool | None:
    """Whether the fallback file is owner-only. `None` where the platform has no such concept."""
    path = token_path(config_dir)
    if os.name != "posix" or not path.exists():
        return None
    return (path.stat().st_mode & 0o077) == 0


# ---------------------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------------------

def verify(server: str, token: str, *, timeout: float = 15.0) -> Identity:
    """Confirm the token against `GET /api/me`, so a revoked device fails at enrol time."""
    request = urllib.request.Request(server.rstrip("/") + "/api/me")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            # Never "network problem": a rejected credential is its own, actionable state.
            raise CredentialError(
                "the server rejected this token (401). It may be revoked, or never existed. "
                "Re-enrol with a token minted by an operator."
            ) from exc
        raise CredentialError(f"the server answered {exc.code} while verifying the token") from exc
    except urllib.error.URLError as exc:
        raise CredentialError(f"cannot reach {server}: {exc.reason}") from exc

    return Identity(
        label=str(payload.get("label") or ""),
        scope=payload.get("scope"),
        client_id=payload.get("client_id"),
        allowed_modes=tuple(payload.get("allowed_modes") or ()),
    )


def enroll(
    server: str,
    token: str,
    *,
    label: str,
    config_dir: Path | None = None,
    prefer_keyring: bool = True,
) -> tuple[Identity, str]:
    """Verify then store. Verification first, so a bad token is never written to disk."""
    identity = verify(server, token)
    backend = store_token(
        token,
        label=identity.label or label,
        config_dir=config_dir,
        prefer_keyring=prefer_keyring,
    )
    return identity, backend
