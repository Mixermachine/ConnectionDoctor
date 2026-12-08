"""Enrolment: the token is stored carefully, verified before it is written, and never echoed.

The failure this guards against is subtle and expensive: a token that looks stored but is revoked
surfaces later as "the connection is broken", and the user spends an evening debugging their ISP.
A rejected credential must be its own state, visible at enrol time.
"""

from __future__ import annotations

import json
import os

import pytest

from client.connectiondoctor_agent.credentials import (
    CredentialError,
    Identity,
    enroll,
    load_token,
    store_token,
    token_file_is_private,
    token_path,
    verify,
)


# ---------------------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------------------

def test_the_token_file_is_owner_only_on_posix(tmp_path) -> None:
    store_token("tok-abc", label="laptop", config_dir=tmp_path, prefer_keyring=False)
    path = token_path(tmp_path)
    assert path.exists()
    assert json.loads(path.read_text())["token"] == "tok-abc"
    if os.name == "posix":
        assert token_file_is_private(tmp_path) is True


def test_a_token_round_trips(tmp_path) -> None:
    store_token("tok-abc", label="laptop", config_dir=tmp_path, prefer_keyring=False)
    label, token = load_token(config_dir=tmp_path)
    assert (label, token) == ("laptop", "tok-abc")


def test_an_empty_token_is_refused(tmp_path) -> None:
    with pytest.raises(CredentialError):
        store_token("", label="laptop", config_dir=tmp_path, prefer_keyring=False)


def test_a_missing_enrolment_says_what_to_run(tmp_path) -> None:
    with pytest.raises(CredentialError) as excinfo:
        load_token(config_dir=tmp_path)
    assert "enroll" in str(excinfo.value)


def test_a_corrupt_file_is_reported_not_silently_ignored(tmp_path) -> None:
    path = token_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    with pytest.raises(CredentialError, match="corrupt"):
        load_token(config_dir=tmp_path)


def test_writing_is_atomic_so_a_crash_cannot_leave_half_a_credential(tmp_path) -> None:
    store_token("first", label="a", config_dir=tmp_path, prefer_keyring=False)
    store_token("second", label="b", config_dir=tmp_path, prefer_keyring=False)
    assert json.loads(token_path(tmp_path).read_text())["token"] == "second"
    assert not list(tmp_path.glob("*.tmp")), "no temporary file may survive"


# ---------------------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_verify_returns_the_identity(monkeypatch) -> None:
    import client.connectiondoctor_agent.credentials as mod

    monkeypatch.setattr(
        mod.urllib.request, "urlopen",
        lambda request, timeout=None: FakeResponse(
            {"label": "laptop", "scope": "request", "client_id": 7, "allowed_modes": ["audio"]}
        ),
    )
    identity = verify("https://example.invalid", "tok")
    assert identity.label == "laptop"
    assert identity.client_id == 7
    assert identity.allowed_modes == ("audio",)


def test_a_rejected_token_is_not_reported_as_a_network_problem(monkeypatch) -> None:
    import urllib.error

    import client.connectiondoctor_agent.credentials as mod

    def raise_401(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_401)
    with pytest.raises(CredentialError) as excinfo:
        verify("https://example.invalid", "tok")
    message = str(excinfo.value)
    assert "401" in message
    assert "revoked" in message
    assert "cannot reach" not in message, "a rejected credential is not a network fault"


def test_an_unreachable_server_says_so(monkeypatch) -> None:
    import urllib.error

    import client.connectiondoctor_agent.credentials as mod

    def raise_url(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_url)
    with pytest.raises(CredentialError, match="cannot reach"):
        verify("https://example.invalid", "tok")


def test_enrol_verifies_before_it_stores(tmp_path, monkeypatch) -> None:
    """A bad token must never reach disk, or it will be retried forever."""
    import urllib.error

    import client.connectiondoctor_agent.credentials as mod

    def raise_401(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_401)
    with pytest.raises(CredentialError):
        enroll("https://example.invalid", "bad", label="laptop", config_dir=tmp_path,
               prefer_keyring=False)
    assert not token_path(tmp_path).exists()


def test_enrol_stores_after_a_successful_verification(tmp_path, monkeypatch) -> None:
    import client.connectiondoctor_agent.credentials as mod

    monkeypatch.setattr(
        mod.urllib.request, "urlopen",
        lambda request, timeout=None: FakeResponse({"label": "laptop", "scope": "request"}),
    )
    identity, backend = enroll(
        "https://example.invalid", "tok", label="laptop", config_dir=tmp_path,
        prefer_keyring=False,
    )
    assert identity.label == "laptop"
    assert backend in ("keyring", "file")
    label, token = load_token(config_dir=tmp_path)
    assert token == "tok"


def test_the_identity_serialises_without_the_token() -> None:
    payload = Identity(label="laptop", scope="request", client_id=1).as_dict()
    assert "token" not in payload


def test_a_token_in_the_keyring_is_loadable_without_knowing_the_label(tmp_path, monkeypatch) -> None:
    """The bug this pins: stored in the keyring, then "not enrolled" because the label was unknown."""
    import client.connectiondoctor_agent.credentials as mod

    class FakeRing:
        def __init__(self) -> None:
            self.store: dict[tuple[str, str], str] = {}

        def set_password(self, service, label, token):
            self.store[(service, label)] = token

        def get_password(self, service, label):
            return self.store.get((service, label))

    ring = FakeRing()
    monkeypatch.setattr(mod, "_keyring", lambda: ring)
    backend = store_token("tok-ring", label="laptop", config_dir=tmp_path)
    assert backend == "keyring"

    label, token = load_token(config_dir=tmp_path)
    assert (label, token) == ("laptop", "tok-ring")
    assert not token_path(tmp_path).exists(), "the secret must not also be written to disk"


def test_the_metadata_file_holds_no_secret(tmp_path) -> None:
    store_token("super-secret", label="laptop", config_dir=tmp_path, prefer_keyring=False)
    meta = (tmp_path / "identity.json").read_text()
    assert "super-secret" not in meta
    assert json.loads(meta)["backend"] == "file"
