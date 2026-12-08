"""The supervisor loop, tested without sockets, threads or a server.

The failures worth pinning: a closed server rendered as an error, a sender crash reported as a
network state, a loop that never ticks, and a state file that stops updating while the process lives.
"""

from __future__ import annotations

import json

import pytest

from client.connectiondoctor_agent.agent import Agent, AgentConfig
from client.connectiondoctor_agent.session import Issued, Outcome, Pending


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeSender:
    def __init__(self, *, fail_on_start: bool = False) -> None:
        self.started = False
        self.stopped = False
        self.fail_on_start = fail_on_start

    def start(self) -> None:
        if self.fail_on_start:
            raise RuntimeError("socket refused")
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def stats(self) -> dict:
        return {"sent": 42}


class FakeClient:
    def __init__(self, outcome: Outcome | Exception) -> None:
        self.outcome = outcome
        self.decisions: list[Outcome] = []

    def request(self, *, modes, duration_s):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def await_decision(self, pending, deadline_s=None):
        return self.decisions.pop(0) if self.decisions else self.outcome


ISSUED = Issued(session_id=5, key=b"k" * 32, duration_s=3, families=("v4",))


def build(tmp_path, outcome, *, sender=None, clock=None):
    clock = clock or FakeClock()
    sender = sender or FakeSender()
    config = AgentConfig(
        server="https://example.invalid",
        label="laptop",
        state_path=tmp_path / "state.json",
        verdict_path=tmp_path / "verdict.md",
        state_interval_s=1.0,
    )
    agent = Agent(
        config=config,
        client=FakeClient(outcome),  # type: ignore[arg-type]
        sender_factory=lambda issued: sender,
        clock=clock,
        wall=lambda: 1000.0 + clock.now,
        sleeper=clock.sleep,
    )
    return agent, sender, clock, config


def state_of(config: AgentConfig) -> dict:
    return json.loads(open(config.state_path, encoding="utf-8").read())


# ---------------------------------------------------------------------------------------
# Admission states
# ---------------------------------------------------------------------------------------

def test_a_closed_server_is_written_as_closed_not_as_an_error(tmp_path) -> None:
    agent, _, _, config = build(tmp_path, Outcome("CLOSED", detail="no grant is armed"))
    run = agent.run(modes=[{"name": "audio"}], duration_s=3)
    assert run.outcome == "CLOSED"
    payload = state_of(config)
    assert payload["state"] == "CLOSED"
    assert payload["is_network_finding"] is False
    assert "no grant is armed" in " ".join(payload["notes"])


def test_a_denied_request_is_written_as_denied(tmp_path) -> None:
    agent, _, _, config = build(tmp_path, Outcome("DENIED", detail="mode_not_granted: video"))
    agent.run(modes=[{"name": "video"}], duration_s=3)
    assert state_of(config)["state"] == "DENIED"


def test_a_pending_request_shows_its_code_and_then_runs(tmp_path) -> None:
    pending = Pending(request_id="r1", request_code="402917", expires_in_s=60.0)
    clock = FakeClock()
    agent, sender, _, config = build(
        tmp_path, Outcome("PENDING APPROVAL", pending=pending), clock=clock
    )
    agent.client.decisions = [Outcome("issued", issued=ISSUED)]  # type: ignore[attr-defined]
    agent.run(modes=[{"name": "audio"}], duration_s=3)

    assert sender.started is True
    assert state_of(config)["state"] == "STOPPED"


def test_a_transport_failure_is_the_only_error_that_mentions_reaching_the_server(tmp_path) -> None:
    from client.connectiondoctor_agent.session import SessionError

    agent, _, _, config = build(tmp_path, SessionError("cannot reach https://x: refused"))
    agent.run(modes=[{"name": "audio"}], duration_s=3)
    payload = state_of(config)
    assert payload["state"] == "ERROR"
    assert any("reaching the server" in note for note in payload["notes"])


# ---------------------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------------------

def test_the_state_is_republished_every_second_while_measuring(tmp_path) -> None:
    clock = FakeClock()
    agent, sender, _, config = build(tmp_path, Outcome("issued", issued=ISSUED), clock=clock)
    run = agent.run(modes=[{"name": "audio"}], duration_s=3)
    assert run.ticks == 3, "a 3 s session at 1 Hz must tick three times"
    assert sender.started and sender.stopped
    assert state_of(config)["state"] == "STOPPED"


def test_the_counters_reach_the_state_file(tmp_path) -> None:
    clock = FakeClock()
    agent, _, _, config = build(tmp_path, Outcome("issued", issued=ISSUED), clock=clock)
    agent.run(modes=[{"name": "audio"}], duration_s=2)
    assert state_of(config)["counters"].get("sent") == 42


def test_a_sender_crash_is_reported_as_ours_not_as_a_network_state(tmp_path) -> None:
    """A dead sender means incomplete evidence; it must never read as a path finding."""
    agent, _, _, config = build(
        tmp_path, Outcome("issued", issued=ISSUED), sender=FakeSender(fail_on_start=True)
    )
    run = agent.run(modes=[{"name": "audio"}], duration_s=3)
    payload = state_of(config)
    assert run.outcome == "ERROR"
    assert payload["state"] == "ERROR"
    assert any("sender failed" in note for note in payload["notes"])
    assert payload["is_network_finding"] is False


def test_the_verdict_file_is_written_alongside_the_state(tmp_path) -> None:
    clock = FakeClock()
    agent, _, _, config = build(tmp_path, Outcome("issued", issued=ISSUED), clock=clock)
    agent.run(modes=[{"name": "audio"}], duration_s=2)
    text = open(config.verdict_path, encoding="utf-8").read()
    assert "ConnectionDoctor" in text
    assert "STOPPED" in text
    text.encode("ascii")


# ---------------------------------------------------------------------------------------
# A live observation of downlink silence -- not a verdict
# ---------------------------------------------------------------------------------------


class EchoSilentSender:
    """Sends, and receives no replies. Configurable so the note can be seen to clear."""

    def __init__(self) -> None:
        self.echoes = 0
        self.sent = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def stats(self) -> dict:
        self.sent += 50
        return {"families": {"v4": {"sent": self.sent, "echoes": self.echoes}}}


ISSUED_ECHO = Issued(
    session_id=5, key=b"k" * 32, duration_s=12, families=("v4",),
    streams=[{"stream_id": 1, "name": "audio", "echo_policy": "all"}],
)


def test_silent_downlink_is_reported_as_an_observation_not_a_finding(tmp_path) -> None:
    """F19: the state must stay OK. `DEGRADED` would claim a network finding we cannot support."""
    sender = EchoSilentSender()
    agent, _, clock, config = build(tmp_path, Outcome("issued", issued=ISSUED_ECHO),
                                     sender=sender)
    agent.run(modes=[{"name": "audio"}], duration_s=12)

    state = state_of(config)
    assert state["state"] == "OK" or state["state"] == "STOPPED"
    assert state["is_network_finding"] is False
    assert state["counters"].get("downlink_silence_s") == 12, (
        "the observation must be a number the reader can check"
    )
    notes = " ".join(state["notes"])
    assert "no echo has returned" in notes
    assert "attribution pending" in notes
    assert "loss" not in notes.lower()


def test_the_observation_clears_when_replies_resume(tmp_path) -> None:
    """A note that never clears trains the reader to ignore it."""
    sender = EchoSilentSender()
    agent, _, clock, config = build(tmp_path, Outcome("issued", issued=ISSUED_ECHO),
                                     sender=sender)
    # Six ticks of silence, then replies start arriving.
    original_stats = sender.stats
    calls = {"n": 0}

    def stats() -> dict:
        calls["n"] += 1
        if calls["n"] > 6:
            sender.echoes += 50
        return original_stats()

    sender.stats = stats  # type: ignore[assignment]
    agent.run(modes=[{"name": "audio"}], duration_s=12)
    state = state_of(config)
    assert "no echo has returned" not in " ".join(state["notes"])


def test_a_session_that_never_asked_for_echo_is_not_called_silent(tmp_path) -> None:
    """No replies expected is a configuration, not a silence."""
    sender = EchoSilentSender()
    issued = Issued(
        session_id=5, key=b"k" * 32, duration_s=12, families=("v4",),
        streams=[{"stream_id": 1, "name": "audio", "echo_policy": "none"}],
    )
    agent, _, clock, config = build(tmp_path, Outcome("issued", issued=issued), sender=sender)
    agent.run(modes=[{"name": "audio"}], duration_s=12)
    state = state_of(config)
    assert "no echo has returned" not in " ".join(state["notes"])
    assert "downlink_silence_s" not in (state.get("counters") or {})
