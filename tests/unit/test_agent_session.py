"""Asking for a session, and reporting the answer without turning it into a network fault.

Every fixture here is a state the server distinguishes and a naive client would flatten into
"connection problem": a closed grant, a denied mode, a revoked token, an expired approval.
"""

from __future__ import annotations

import pytest

from client.connectiondoctor_agent.session import (
    Issued,
    Outcome,
    Pending,
    SessionClient,
    SessionError,
    classify_refusal,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def client_with(responses, clock=None):
    """A SessionClient whose transport replays `responses` (status, payload) in order.

    Patched on the INSTANCE, not the class: patching the class leaked into every later test in the
    file, which is how a transport test failed for a reason that had nothing to do with transport.
    """
    import types

    clock = clock or FakeClock()
    queue = list(responses)

    def fake_request(self, method, path, body=None):
        if not queue:
            raise AssertionError(f"unexpected request {method} {path}")
        return queue.pop(0)

    client = SessionClient("https://example.invalid", "tok", sleeper=clock.sleep, clock=clock)
    client._request = types.MethodType(fake_request, client)  # type: ignore[method-assign]
    return client, clock


ISSUED = {
    "session_id": 11,
    "key": "ab" * 32,
    "duration_s": 600,
    "families": ["v4", "v6"],
    "streams": [{"stream_id": 1, "name": "audio"}],
    "udp": {"v4": 8443, "v6": 8443},
}


# ---------------------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------------------

def test_an_auto_approved_session_is_issued_immediately() -> None:
    client, _ = client_with([(201, ISSUED)])
    outcome = client.request(modes=[{"name": "audio"}], duration_s=600)
    assert outcome.state == "issued"
    assert outcome.issued is not None
    assert outcome.issued.session_id == 11
    assert outcome.issued.key == bytes.fromhex("ab" * 32)
    assert outcome.issued.udp == {"v4": 8443, "v6": 8443}


def test_a_closed_server_is_reported_as_closed_not_as_a_network_fault() -> None:
    client, _ = client_with([(503, {"error": "server is closed", "code": "closed"})])
    outcome = client.request(modes=[{"name": "audio"}], duration_s=600)
    assert outcome.state == "CLOSED"
    assert outcome.is_network_fault is False
    assert "grant" in outcome.detail


def test_a_mode_outside_the_grant_is_denied() -> None:
    client, _ = client_with([(403, {"error": "mode_not_granted: video", "code": "mode_not_granted"})])
    outcome = client.request(modes=[{"name": "video"}], duration_s=600)
    assert outcome.state == "DENIED"
    assert outcome.is_network_fault is False


def test_a_revoked_token_says_revoked() -> None:
    outcome = classify_refusal(401, {})
    assert outcome.state == "DEVICE REVOKED"
    assert outcome.is_network_fault is False


@pytest.mark.parametrize("status,code", [(503, "closed"), (403, "mode_not_granted"),
                                         (429, "session_limit"), (413, "byte_budget")])
def test_no_admission_refusal_is_ever_a_network_fault(status: int, code: str) -> None:
    assert classify_refusal(status, {"code": code}).is_network_fault is False


def test_only_a_transport_failure_is_a_network_fault() -> None:
    assert Outcome("ERROR", detail="cannot reach").is_network_fault is True


# ---------------------------------------------------------------------------------------
# Waiting for approval
# ---------------------------------------------------------------------------------------

PENDING = {
    "request_id": "abc123",
    "request_code": "402917",
    "expires_in_s": 60.0,
    "modes": ["audio"],
}


def test_a_pending_request_shows_the_six_digit_code() -> None:
    client, _ = client_with([(202, PENDING)])
    outcome = client.request(modes=[{"name": "audio"}], duration_s=600)
    assert outcome.state == "PENDING APPROVAL"
    assert outcome.pending is not None
    assert outcome.pending.request_code == "402917"


def test_approval_arrives_after_polling() -> None:
    client, _ = client_with([
        (202, PENDING),
        (202, {"state": "pending"}),
        (200, {"state": "approved", "session": ISSUED}),
    ])
    outcome = client.request(modes=[{"name": "audio"}], duration_s=600)
    assert outcome.pending is not None
    decided = client.await_decision(outcome.pending)
    assert decided.state == "issued"
    assert decided.issued is not None


def test_a_denial_is_reported_with_its_reason() -> None:
    pending = Pending.from_payload(PENDING)
    client, _ = client_with([(200, {"state": "denied", "reason": "not tonight"})])
    outcome = client.await_decision(pending)
    assert outcome.state == "DENIED"
    assert "not tonight" in outcome.detail
    assert outcome.is_network_fault is False


def test_an_expired_request_is_expired_not_a_failure() -> None:
    """The operator did not answer; that is a different fact from the server being unreachable."""
    clock = FakeClock()
    client, _ = client_with(
        [(202, {"state": "pending"})] * 40, clock=clock
    )
    pending = Pending.from_payload(PENDING)
    outcome = client.await_decision(pending, deadline_s=10.0)
    assert outcome.state == "EXPIRED"
    assert outcome.is_network_fault is False


def test_the_poll_loop_does_not_spin() -> None:
    clock = FakeClock()
    client, _ = client_with([(202, {"state": "pending"})] * 5, clock=clock)
    pending = Pending.from_payload(PENDING)
    client.await_decision(pending, deadline_s=4.0)
    assert clock.now >= 4.0, "the loop must sleep between polls, not busy-wait"


# ---------------------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------------------

def test_a_transport_failure_raises_rather_than_returning_an_outcome() -> None:
    """The one case that is genuinely connectivity must be distinguishable at the call site."""
    import urllib.error

    client = SessionClient("https://example.invalid", "tok")
    original = urllib.request.urlopen

    def boom(request, timeout=None):
        raise urllib.error.URLError("no route to host")

    urllib.request.urlopen = boom
    try:
        with pytest.raises(SessionError, match="cannot reach"):
            client.request(modes=[{"name": "audio"}], duration_s=1)
    finally:
        urllib.request.urlopen = original


def test_an_issued_payload_without_a_key_is_rejected() -> None:
    with pytest.raises(KeyError):
        Issued.from_payload({"session_id": 1})
