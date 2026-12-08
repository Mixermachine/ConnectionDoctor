"""The two files the user and the UI actually look at: `state.json` and `verdict.md`.

Both are written **atomically** (temp file + `os.replace`), because a reader that catches a
half-written file will believe it: a truncated verdict reads as "nothing is wrong".

Three states exist that are *not* network findings, and each must render as itself:

* ``CLOSED``        - the server has no grant armed. Not a fault; an operator has not opened a window.
* ``DEVICE REVOKED`` / ``NOT ENROLLED`` - the credential is not usable. Never "cannot connect".
* ``PENDING APPROVAL`` / ``DENIED`` - admission has not accepted this session.

And one state that is about *us*: **`STALE`**. If the agent has not updated `state.json` within
`STALE_AFTER_S`, the UI and the verdict file must say so. A frozen agent that keeps displaying its
last good reading is worse than no display at all, because the last good reading is exactly what a
user wants to believe during a stall.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STALE_AFTER_S = 5.0

# Every state the UI may render. Anything outside this set is a bug, not a new state.
STATES = (
    "STARTING",
    "OK",
    "DEGRADED",
    "STALL",
    "PENDING APPROVAL",
    "DENIED",
    "CLOSED",
    "NOT ENROLLED",
    "DEVICE REVOKED",
    "ERROR",
    "STOPPED",
)

NON_NETWORK_STATES = frozenset(
    {"CLOSED", "NOT ENROLLED", "DEVICE REVOKED", "PENDING APPROVAL", "DENIED"}
)


@dataclass(slots=True)
class Layer:
    """One leg of evidence, with its own age so a stale layer cannot hide behind a fresh one."""

    name: str
    state: str
    age_s: float = 0.0
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "state": self.state, "age_s": round(self.age_s, 3),
                "detail": self.detail}


@dataclass(slots=True)
class AgentState:
    state: str = "STARTING"
    updated_epoch: float = field(default_factory=time.time)
    label: str = ""
    server: str = ""
    session_id: int | None = None
    verdict: str = ""
    provisional: bool = True
    layers: list[Layer] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    counters: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"state={self.state!r} is not one of {STATES}")

    @property
    def is_network_finding(self) -> bool:
        return self.state not in NON_NETWORK_STATES and self.state in ("STALL", "DEGRADED")

    def age_s(self, now: float | None = None) -> float:
        return max(0.0, (now if now is not None else time.time()) - self.updated_epoch)

    def is_stale(self, now: float | None = None, *, stale_after: float = STALE_AFTER_S) -> bool:
        """Whether this state is too old to display as current.

        `STALE` is not a network state: it means the agent itself stopped reporting, and it must
        outrank the last good reading rather than being shown alongside it.
        """
        if self.state in ("STOPPED",):
            return False
        return self.age_s(now) > stale_after

    def displayed_state(self, now: float | None = None) -> str:
        return "STALE" if self.is_stale(now) else self.state

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        moment = now if now is not None else time.time()
        return {
            "state": self.displayed_state(moment),
            "raw_state": self.state,
            "stale": self.is_stale(moment),
            "age_s": round(self.age_s(moment), 3),
            "updated_epoch": self.updated_epoch,
            "label": self.label,
            "server": self.server,
            "session_id": self.session_id,
            "verdict": self.verdict,
            "provisional": self.provisional,
            "is_network_finding": self.is_network_finding,
            "layers": [layer.as_dict() for layer in self.layers],
            "notes": list(self.notes),
            "counters": dict(self.counters),
        }


def write_atomic(path: Path | str, text: str) -> None:
    """Replace a file in one step, so a reader never sees a half-written verdict."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


def write_state(path: Path | str, state: AgentState, *, now: float | None = None) -> None:
    write_atomic(path, json.dumps(state.as_dict(now), indent=2, sort_keys=True) + "\n")


def read_state(path: Path | str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def render_markdown(state: AgentState, *, now: float | None = None) -> str:
    """`verdict.md`, which is what someone pastes into a ticket or reads at 2am."""
    moment = now if now is not None else time.time()
    shown = state.displayed_state(moment)
    lines = [f"# ConnectionDoctor - {shown}", ""]

    if shown == "STALE":
        lines += [
            f"The agent has not updated for {state.age_s(moment):.0f} s (limit {STALE_AFTER_S:.0f} s).",
            "",
            "**This is not a network reading.** The last known state is shown below for context and "
            "must not be read as current.",
            "",
        ]

    lines += [f"- state: `{shown}`" + (f" (was `{state.state}`)" if shown != state.state else ""),
              f"- updated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(state.updated_epoch))}",
              f"- device: {state.label or 'unknown'}",
              f"- server: {state.server or 'unknown'}"]
    if state.session_id is not None:
        lines.append(f"- session: {state.session_id}")
    if state.verdict:
        lines += ["", f"```\n{state.verdict}\n```"]
        if state.provisional:
            lines += ["", "_provisional: this verdict may correct itself after reconciliation._"]

    if state.layers:
        lines += ["", "| layer | state | age s | detail |", "|---|---|---|---|"]
        for layer in state.layers:
            lines.append(
                f"| {layer.name} | {layer.state} | {layer.age_s:.1f} | {layer.detail} |"
            )

    if state.notes:
        lines += ["", "Notes:"] + [f"- {note}" for note in state.notes]

    if state.state in NON_NETWORK_STATES:
        lines += [
            "",
            "This state is about admission or credentials, not about the network. It must not be "
            "read as a connectivity fault.",
        ]
    return "\n".join(lines) + "\n"
