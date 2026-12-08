"""The composed verdict: five fields, and a `mode` with preconditions that must actually be met.

The plan's target output is::

    A:path B:beyond-gateway up:silent down:unobserved mode:hard-down

Four of those fields come from the ladder (`attribution.py`). This module adds the fifth, `mode`, and
enforces the preconditions, because `mode` is where a tool is most tempted to over-claim:

* **`hard-down` requires a *failed* fresh probe AND a WebSocket timeout.** One of the two is not
  enough: a ws timeout alone is a half-open socket, and a failed probe alone is a moment of silence.
  Reporting `hard-down` from either would turn "the call froze for two seconds" into "the internet is
  down", which is precisely the misdiagnosis the brief forbids.
* **`half-open` requires the opposite family's ws to still be alive.** Without that, a timeout is
  indistinguishable from a total outage, and the distinguishing fact is the one thing that makes the
  label useful.
* **`n/a` whenever axis A is not `path` or `failed-resume`.** A client-side stall or an
  instrument veto has no path mode, and inventing one would attach a network claim to a local fault.

Naming note: the plan writes `up:loss`. This module writes `up:silent`, and the two are the same
field. "Silent" is used because the plan's own integrity rule forbids the word "loss" for anything
that was not observed, and a field name is the easiest place for that rule to erode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

LEG_STATES = frozenset({"silent", "flowing", "unobserved"})
MODES = frozenset({"hard-down", "half-open", "not-observed", "n/a"})
NETWORK_AXIS_A = frozenset({"path", "failed-resume"})


@dataclass(slots=True)
class Legs:
    """Per-leg observation. `unobserved` is the default: silence is not evidence of itself."""

    up: str = "unobserved"
    down: str = "unobserved"

    def __post_init__(self) -> None:
        for name, value in (("up", self.up), ("down", self.down)):
            if value not in LEG_STATES:
                raise ValueError(f"{name}={value!r} is not in {sorted(LEG_STATES)}")


@dataclass(slots=True)
class ModeEvidence:
    """The two facts `hard-down` needs, plus the one `half-open` needs."""

    fresh_probe_failed: bool = False
    ws_timeout: bool = False
    ws_alive_other_family: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class FinalVerdict:
    axis_a: str
    axis_b: str
    axis_c: str
    legs: Legs
    mode: str
    scope: str = "n/a"
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode={self.mode!r} is not in {sorted(MODES)}")

    @property
    def is_network_claim(self) -> bool:
        return self.axis_a in NETWORK_AXIS_A

    def render(self) -> str:
        return (
            f"A:{self.axis_a} B:{self.axis_b} C:{self.axis_c} "
            f"up:{self.legs.up} down:{self.legs.down} mode:{self.mode} scope:{self.scope}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "axis_a": self.axis_a,
            "axis_b": self.axis_b,
            "axis_c": self.axis_c,
            "up": self.legs.up,
            "down": self.legs.down,
            "mode": self.mode,
            "scope": self.scope,
            "is_network_claim": self.is_network_claim,
            "notes": self.notes,
        }


def decide_mode(axis_a: str, evidence: ModeEvidence | None) -> str:
    """The fifth field, with its preconditions enforced in one place."""
    if axis_a not in NETWORK_AXIS_A:
        return "n/a"
    if evidence is None:
        return "not-observed"
    if evidence.fresh_probe_failed and evidence.ws_timeout:
        return "hard-down"
    if evidence.ws_timeout and evidence.ws_alive_other_family:
        return "half-open"
    return "not-observed"


def classify(
    *,
    axis_a: str,
    axis_b: str,
    axis_c: str,
    legs: Legs | None = None,
    scope: str = "n/a",
    evidence: ModeEvidence | None = None,
    notes: list[str] | None = None,
) -> FinalVerdict:
    legs = legs or Legs()
    mode = decide_mode(axis_a, evidence)
    collected = list(notes or [])

    if mode == "hard-down" and evidence is not None:
        collected.append(
            "hard-down required a failed fresh probe and a WebSocket timeout; both were observed"
        )
    if mode == "half-open" and evidence is not None:
        collected.append(
            "the socket timed out while the opposite family stayed alive: a half-open connection, "
            "not a total outage"
        )
    if axis_a not in NETWORK_AXIS_A:
        collected.append("no path mode is reported: axis A is not a path finding")
    # One unobserved leg is enough to say so. A verdict that reads `up:silent down:unobserved`
    # invites the reader to assume the downlink was fine; it was not measured.
    unobserved = [name for name in ("up", "down") if getattr(legs, name) == "unobserved"]
    if unobserved:
        collected.append(
            f"unobserved leg(s): {', '.join(unobserved)} -- this verdict says nothing about "
            "which direction failed for those"
        )
    return FinalVerdict(
        axis_a=axis_a,
        axis_b=axis_b,
        axis_c=axis_c,
        legs=legs,
        mode=mode,
        scope=scope,
        notes=collected,
    )
