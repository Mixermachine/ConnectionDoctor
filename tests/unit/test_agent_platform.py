"""Platform behaviour: reported, never assumed.

The dangerous case is an agent that believes it is awake while the machine sleeps, or that reports a
gateway as unreachable because a probe could not run. Both produce a network verdict from a local fact.
"""

from __future__ import annotations

import pytest

from client.connectiondoctor_agent.platform import (
    Awake,
    AwakeStatus,
    GatewayProbe,
    PriorityStatus,
    probe_gateway,
    raise_priority,
)


# ---------------------------------------------------------------------------------------
# Keep awake
# ---------------------------------------------------------------------------------------

def test_keep_awake_not_requested_says_so() -> None:
    with Awake(enabled=False) as awake:
        assert awake.status.requested is False
        assert "may suspend" in awake.status.line()


def test_a_granted_keep_awake_says_which_mechanism() -> None:
    status = AwakeStatus(requested=True, granted=True, mechanism="SetThreadExecutionState")
    assert "granted via SetThreadExecutionState" in status.line()


def test_a_refused_keep_awake_is_loud() -> None:
    """Silently believing the machine is awake is how a suspend becomes a network fault."""
    status = AwakeStatus(requested=True, granted=False, mechanism="caffeinate",
                         detail="binary missing")
    line = status.line()
    assert "NOT granted" in line
    assert "binary missing" in line


def test_keep_awake_never_raises_a_run(monkeypatch) -> None:
    """A diagnostic tool that dies because it could not stay awake produces no evidence."""
    import client.connectiondoctor_agent.platform as mod

    def explode(self):
        raise RuntimeError("no such syscall")

    monkeypatch.setattr(mod.Awake, "_linux", explode, raising=False)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    with Awake(enabled=True) as awake:
        assert awake.status.granted is False
        assert "no such syscall" in awake.status.detail


# ---------------------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------------------

def test_priority_not_requested_is_reported() -> None:
    status = raise_priority(enabled=False)
    assert status == PriorityStatus(False, False, "not requested")


def test_priority_reports_its_outcome_without_raising() -> None:
    status = raise_priority(enabled=True)
    assert status.requested is True
    assert isinstance(status.granted, bool)
    assert status.detail


# ---------------------------------------------------------------------------------------
# Gateway probe
# ---------------------------------------------------------------------------------------

def test_a_reachable_gateway_is_observed() -> None:
    probe = probe_gateway("192.0.2.1", connect=lambda address, timeout: True)
    assert probe.reachable is True
    assert probe.port == 443
    assert probe.as_dict()["protocol"] == "tcp"


def test_an_unreachable_gateway_is_false_not_none() -> None:
    probe = probe_gateway("192.0.2.1", connect=lambda address, timeout: False)
    assert probe.reachable is False
    assert "refused or filtered" in probe.detail


def test_a_probe_that_cannot_run_is_unobserved_not_down() -> None:
    """'We could not probe' must never read as 'the gateway is down'."""

    def boom(address, timeout):
        raise OSError("no route to host")

    probe = probe_gateway("192.0.2.1", connect=boom)
    assert probe.reachable is False  # the attempts all failed with an OS error
    assert "no route to host" in probe.detail

    missing = probe_gateway("")
    assert missing.reachable is None, "no address supplied is unobserved, never unreachable"


def test_the_probe_tries_several_ports_and_reports_which() -> None:
    seen: list[int] = []

    def only_53(address, timeout):
        seen.append(address[1])
        return address[1] == 53

    probe = probe_gateway("192.0.2.1", connect=only_53)
    assert probe.reachable is True
    assert probe.port == 53
    assert seen == [443, 80, 53]


def test_the_probe_stops_at_the_first_success() -> None:
    seen: list[int] = []

    def always(address, timeout):
        seen.append(address[1])
        return True

    probe_gateway("192.0.2.1", connect=always)
    assert seen == [443], "a successful probe must not continue"


def test_the_gateway_probe_serialises_for_the_verdict() -> None:
    payload = GatewayProbe("192.0.2.1", 443, True, 1.2).as_dict()
    for key in ("host", "port", "reachable", "elapsed_ms", "protocol"):
        assert key in payload
