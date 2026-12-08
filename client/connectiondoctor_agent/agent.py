"""The supervisor: one loop that owns a session, writes state at 1 Hz, and reports honestly.

What this loop must never do is conflate three different things:

* **A transport failure** — the server is unreachable. This is the only `ERROR` that suggests
  connectivity, and even then it is a *fact about reaching the server*, not a verdict about the path.
* **An admission state** — closed, pending, denied. The agent reports it and waits or stops.
* **A sender failure** — the measurement child died. That is ours, and it produces
  `insufficient-attribution` downstream rather than a network finding.

The loop is written around an injected `sender_factory` so the whole supervisor can be tested without
sockets, threads or a server: the alternative is a supervisor whose only test is a live run, which is
how a loop that never ticks ships.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from client.connectiondoctor_agent.session import (
    Issued,
    Outcome,
    SessionClient,
    SessionError,
)
from client.connectiondoctor_agent.verdict import AgentState, Layer, write_atomic, write_state

STATE_INTERVAL_S = 1.0


class Sender(Protocol):
    """Whatever actually emits packets. Kept minimal so the loop is testable."""

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def stats(self) -> dict[str, Any]: ...


SenderFactory = Callable[[Issued], Sender]


@dataclass(slots=True)
class AgentConfig:
    server: str
    label: str = ""
    state_path: Path | str = "state.json"
    verdict_path: Path | str = "verdict.md"
    state_interval_s: float = STATE_INTERVAL_S
    families: tuple[str, ...] = ("v4", "v6")


@dataclass(slots=True)
class AgentRun:
    """What one run produced, for the caller and for the tests."""

    final: AgentState
    ticks: int = 0
    outcome: str = ""
    sender_stats: dict[str, Any] = field(default_factory=dict)


class Agent:
    def __init__(
        self,
        *,
        config: AgentConfig,
        client: SessionClient,
        sender_factory: SenderFactory,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        on_tick: Callable[[AgentState], None] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.sender_factory = sender_factory
        self.clock = clock
        self.wall = wall
        self.sleeper = sleeper
        self.on_tick = on_tick
        self.state = AgentState(
            state="STARTING", label=config.label, server=config.server, updated_epoch=wall()
        )

    # -- publishing ------------------------------------------------------------
    def publish(self, state: AgentState | None = None) -> AgentState:
        current = state or self.state
        current.updated_epoch = self.wall()
        write_state(self.config.state_path, current, now=self.wall())
        from client.connectiondoctor_agent.verdict import render_markdown

        write_atomic(self.config.verdict_path, render_markdown(current, now=self.wall()))
        if self.on_tick is not None:
            self.on_tick(current)
        return current

    def _fail(self, state_name: str, detail: str, *, note: str = "") -> AgentRun:
        self.state = AgentState(
            state=state_name,
            label=self.config.label,
            server=self.config.server,
            updated_epoch=self.wall(),
            notes=[n for n in (detail, note) if n],
        )
        self.publish()
        return AgentRun(final=self.state, outcome=state_name)

    # -- the run ---------------------------------------------------------------
    def run(self, *, modes: list[dict[str, Any]], duration_s: int) -> AgentRun:
        try:
            outcome = self.client.request(modes=modes, duration_s=duration_s)
        except SessionError as exc:
            # The only case that is genuinely about reaching the server.
            return self._fail("ERROR", f"cannot reach the server: {exc}",
                              note="this is a fact about reaching the server, not a verdict on the path")

        if outcome.state == "PENDING APPROVAL":
            pending = outcome.pending
            self.state = AgentState(
                state="PENDING APPROVAL",
                label=self.config.label,
                server=self.config.server,
                updated_epoch=self.wall(),
                notes=[
                    f"request code {pending.request_code if pending else '?'}",
                    "an operator must approve this session; the request expires on its own",
                ],
            )
            self.publish()
            try:
                outcome = self.client.await_decision(pending)  # type: ignore[arg-type]
            except SessionError as exc:
                return self._fail("ERROR", f"lost the server while waiting for approval: {exc}")

        if outcome.state != "issued" or outcome.issued is None:
            return self._fail(outcome.state, outcome.detail or outcome.state)

        return self._measure(outcome)

    def _measure(self, outcome: Outcome) -> AgentRun:
        issued = outcome.issued
        assert issued is not None
        sender: Sender | None = None
        ticks = 0
        try:
            sender = self.sender_factory(issued)
            sender.start()
            self.state = AgentState(
                state="OK",
                label=self.config.label,
                server=self.config.server,
                session_id=issued.session_id,
                updated_epoch=self.wall(),
                provisional=True,
                layers=[Layer("session", "issued", 0.0, f"{issued.duration_s}s")],
            )
            self.publish()

            started = self.clock()
            while True:
                elapsed = self.clock() - started
                if elapsed >= issued.duration_s:
                    break
                self.sleeper(self.config.state_interval_s)
                ticks += 1
                stats = sender.stats()
                self.state.counters = stats
                self.state.layers = [
                    Layer("session", "active", elapsed, f"{issued.duration_s}s"),
                ]
                self.publish()

            sender.stop()
            self.state.state = "STOPPED"
            self.state.updated_epoch = self.wall()
            self.state.notes = ["the session reached its planned duration"]
            self.publish()
            return AgentRun(final=self.state, ticks=ticks, outcome="STOPPED",
                            sender_stats=sender.stats())
        except Exception as exc:
            # A sender failure is ours. It must not surface as a network state.
            if sender is not None:
                try:
                    sender.stop()
                except Exception:  # pragma: no cover - best effort
                    pass
            return self._fail(
                "ERROR",
                f"the measurement sender failed: {type(exc).__name__}: {exc}",
                note="a sender failure means the evidence is incomplete; it is not a path finding",
            )
