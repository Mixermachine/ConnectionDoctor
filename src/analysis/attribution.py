"""The attribution ladder: who was silent, where it broke, and how.

A server-side silence of *G* ms has four causes — path loss, a client sender stall, a client machine
freeze, or a deliberate pause — and this module must separate all four before anything is said about
a network. It is the place where this project is most likely to produce a confident wrong answer, so
the structure is deliberately rigid:

* **Axis 0, integrity, can veto everything.** If our own instrument dropped something, or the clock
  stepped, or the pod restarted, the answer is `instrument-uncertain` and the other axes are *not
  reported*. A partial answer invites a reader to infer the rest.
* **Axes A, B and C are computed independently**, and first-match-wins applies only *inside* one
  axis. A single first-match chain produced two failures in review: a total stall short-circuited
  before the relay direction could be read, and the same fault got two different labels depending on
  which branch it entered.
* **Axis A order is fixed**: pause exclusion → machine freeze → ledger → insufficient. The machine
  check comes *before* the ledger because a freeze leaves the last flushed segment `closed` but empty
  for the frozen span, which would otherwise be mislabelled as a sender stall.
* **A missing ledger is never evidence of the network.** It is `insufficient-attribution`, and that
  is a different claim from `path`.

Vocabulary: `observed`, `not observed`, `client-side`, `ours`. The words "loss" and "down" are not
used for anything that was not measured, and `uplink-silent` is used where an older draft said
"uplink loss" — silence is what was seen; loss is what it might mean.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# -- axis vocabularies -----------------------------------------------------------------
AXIS_A = frozenset(
    {
        "path",
        "client-send-stall",
        "client-sender-exit",
        "client-machine-sleep-or-freeze",
        "excluded:scheduled-pause",
        "failed-resume",
        "insufficient-attribution",
        "instrument-uncertain",
    }
)
AXIS_B = frozenset({"gateway-local", "beyond-gateway", "n/a"})
AXIS_C = frozenset({"family-specific", "family-common", "n/a"})
DIRECTION = frozenset({"uplink-silent", "downlink-silent", "both-silent", "unknown", "n/a"})
SCOPE = frozenset({"V4-ONLY", "V6-ONLY", "BOTH", "n/a"})

MACHINE_FREEZE_MS = 2000.0
DEFAULT_RESUME_DEADLINE_MS = 1000.0


@dataclass(slots=True)
class Integrity:
    """Axis 0 inputs: everything that means *we* cannot answer, whatever happened on the wire."""

    rxq_dropped_delta: int = 0
    ring_dropped: int = 0
    echo_tx_dropped: int = 0
    writer_dropped: int = 0
    server_hold_high: bool = False
    clock_regime: str = "stable"
    pod_restart: bool = False

    def vetoes(self) -> str | None:
        if self.pod_restart:
            return "the server restarted inside the interval"
        if self.rxq_dropped_delta:
            return f"the kernel dropped {self.rxq_dropped_delta} datagram(s) for this socket"
        if self.ring_dropped:
            return f"our own ring dropped {self.ring_dropped} datagram(s)"
        if self.echo_tx_dropped:
            return f"the downlink queue dropped {self.echo_tx_dropped} reply/replies"
        if self.writer_dropped:
            # We cannot tell WHICH rows went: a dropped bucket is a hole (tolerable, treated as
            # unobserved) but a dropped send-ledger row makes `sent` too low and HIDES a deficit. A
            # rule that can only produce a false negative has to veto rather than answer.
            return (
                f"our writer dropped {self.writer_dropped} row(s) for this session, so the stored "
                "evidence is incomplete in an unknown place"
            )
        if self.server_hold_high:
            return "the server held packets too long to call the silence the path's"
        if self.clock_regime == "clock_unstable":
            return "the wall clock stepped inside the interval"
        return None


@dataclass(slots=True)
class LedgerEvidence:
    """What the client's send ledger proves — and it proves only that `sendto()` was attempted."""

    status: str = "missing"  # complete | unclosed | missing
    covers_missing_range: bool = False
    heartbeat_continued: bool = False


@dataclass(slots=True)
class MachineEvidence:
    wall_vs_mono_divergence_ms: float = 0.0
    machine_sleep_detected: bool = False


@dataclass(slots=True)
class PauseWindow:
    start_ns: int
    end_ns: int
    resume_ms: float | None = None
    resume_deadline_ms: float = DEFAULT_RESUME_DEADLINE_MS


@dataclass(slots=True)
class PathEvidence:
    """Axis B and C inputs, used only once axis A has said `path`."""

    gateway_tcp_ok: bool | None = None
    beyond_gateway_ok: bool | None = None
    family_flowing: dict[str, bool] = field(default_factory=dict)
    # Per-family impairment, measured second by second: a family is impaired when it recorded zero
    # in a second while another family recorded something. `family_flowing` answers "did anything ever
    # arrive", which stays true across a two-second blackout -- so a v4 blackout while v6 flowed was
    # invisible to the differential, and the one axis built for the ISP conversation stayed `n/a`.
    family_impaired: dict[str, bool] = field(default_factory=dict)
    # Direction evidence, kept separate from "where". A ledger entry proves an uplink attempt; an
    # echo absent from the client's receive log proves the downlink leg. Neither implies the other,
    # and reporting a direction without evidence would invent half of the user's symptom.
    uplink_observed: bool | None = None
    downlink_observed: bool | None = None


@dataclass(slots=True)
class Verdict:
    axis_a: str
    axis_b: str = "n/a"
    axis_c: str = "n/a"
    direction: str = "n/a"
    scope: str = "n/a"
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name, value, allowed in (
            ("axis_a", self.axis_a, AXIS_A),
            ("axis_b", self.axis_b, AXIS_B),
            ("axis_c", self.axis_c, AXIS_C),
            ("direction", self.direction, DIRECTION),
            ("scope", self.scope, SCOPE),
        ):
            if value not in allowed:
                raise ValueError(f"{name}={value!r} is not in the vocabulary {sorted(allowed)}")

    @property
    def answers_the_network(self) -> bool:
        """Whether axes B/C were reachable at all. Anything else must not be read as a network claim."""
        return self.axis_a in ("path", "failed-resume")

    def as_dict(self) -> dict[str, Any]:
        return {
            "axis_a": self.axis_a,
            "axis_b": self.axis_b,
            "axis_c": self.axis_c,
            "direction": self.direction,
            "scope": self.scope,
            "answers_the_network": self.answers_the_network,
            "notes": self.notes,
        }

    def render(self) -> str:
        return (
            f"A:{self.axis_a} B:{self.axis_b} C:{self.axis_c} "
            f"direction:{self.direction} scope:{self.scope}"
        )


def attribute(
    *,
    gap_start_ns: int,
    gap_end_ns: int,
    integrity: Integrity | None = None,
    machine: MachineEvidence | None = None,
    ledger: LedgerEvidence | None = None,
    pause: PauseWindow | None = None,
    path: PathEvidence | None = None,
    resume_deadline_ms: float = DEFAULT_RESUME_DEADLINE_MS,
) -> Verdict:
    """Compose the three axes for one gap. The order below is the design, not an implementation
    detail: each step exists because the step after it would otherwise be reached wrongly."""
    integrity = integrity or Integrity()
    machine = machine or MachineEvidence()
    ledger = ledger or LedgerEvidence()

    # -- Axis 0: can we answer at all? -----------------------------------------
    veto = integrity.vetoes()
    if veto is not None:
        return Verdict(
            axis_a="instrument-uncertain",
            notes=[veto, "axes B and C are not reported: a partial answer invites the wrong inference"],
        )

    # -- Axis A step 1: a scheduled pause is excluded, but its resume is graded --
    if pause is not None and gap_start_ns < pause.end_ns and gap_end_ns > pause.start_ns:
        if pause.resume_ms is not None and pause.resume_ms <= pause.resume_deadline_ms:
            return Verdict(
                axis_a="excluded:scheduled-pause",
                notes=[
                    f"the pause was planned and resumed in {pause.resume_ms:.0f} ms "
                    f"(deadline {pause.resume_deadline_ms:.0f} ms)",
                    "excluded from gap statistics; a planned pause is not a stall",
                ],
            )
        # The pause did not resume: that is the finding T3 exists for, so it is graded like a gap.
        verdict = _axes_bc(path)
        verdict.axis_a = "failed-resume"
        verdict.notes.insert(
            0,
            "the pause did not resume"
            + (
                f" within {pause.resume_deadline_ms:.0f} ms (resume_ms={pause.resume_ms})"
                if pause.resume_ms is not None
                else " (nothing arrived)"
            ),
        )
        return verdict

    # -- Axis A step 2: positive machine-freeze evidence wins over the ledger ---
    if machine.machine_sleep_detected or machine.wall_vs_mono_divergence_ms > MACHINE_FREEZE_MS:
        return Verdict(
            axis_a="client-machine-sleep-or-freeze",
            notes=[
                f"the client's wall clock and monotonic clock diverged by "
                f"{machine.wall_vs_mono_divergence_ms:.0f} ms"
                + (" (sleep was reported)" if machine.machine_sleep_detected else ""),
                "checked before the ledger: a freeze leaves the last segment closed but empty",
            ],
        )

    # -- Axis A step 3: the ledger ---------------------------------------------
    if ledger.status == "complete":
        if ledger.covers_missing_range:
            verdict = _axes_bc(path)
            verdict.axis_a = "path"
            verdict.notes.insert(
                0,
                "the client attempted these sends; they did not arrive — the path is the remaining "
                "explanation, which is what axes B and C are for",
            )
            return verdict
        if ledger.heartbeat_continued:
            return Verdict(
                axis_a="client-send-stall",
                notes=["the ledger has no entries for the missing range, but the sender was alive"],
            )
        return Verdict(
            axis_a="client-sender-exit",
            notes=["no ledger entries for the range and the heartbeat stopped: the sender exited"],
        )

    # -- Axis A step 4: no usable ledger ---------------------------------------
    return Verdict(
        axis_a="insufficient-attribution",
        notes=[
            f"the send ledger is {ledger.status}",
            "a missing ledger entry is never sufficient to exclude the network, and it is never "
            "sufficient to blame it either",
        ],
    )


def _axes_bc(path: PathEvidence | None) -> Verdict:
    """Axes B and C, computed independently, only reachable once axis A said `path`."""
    if path is None:
        return Verdict(
            axis_a="path",
            axis_b="n/a",
            axis_c="n/a",
            direction="unknown",
            scope="n/a",
            notes=["no gateway or family evidence was supplied: where it broke is not observed"],
        )

    # Axis B: where. First match inside this axis only.
    if path.gateway_tcp_ok is False:
        axis_b = "gateway-local"
        b_note = "TCP to the gateway failed: the break is on this side of it"
    elif path.beyond_gateway_ok is False:
        axis_b = "beyond-gateway"
        b_note = "the gateway answered but beyond it did not: the break is past the gateway"
    elif path.gateway_tcp_ok is True and path.beyond_gateway_ok is True:
        axis_b = "n/a"
        b_note = (
            "TCP reached both the gateway and beyond it while UDP was silent: 'where' cannot be "
            "read from reachability alone, and a UDP-specific impairment is a different finding"
        )
    else:
        axis_b = "n/a"
        b_note = "no gateway evidence was supplied: 'where' is not observed"

    # Axis C: how, from the family differential. Independent of axis B.
    # Impairment first (second-by-second), because it survives a burst that "flowing" cannot see;
    # then the coarser "nothing ever arrived" case.
    impaired = path.family_impaired
    flowing = path.family_flowing
    if impaired:
        silent = sorted(f for f, bad in impaired.items() if bad)
        alive = sorted(f for f, bad in impaired.items()
                       if not bad and flowing.get(f, False))
    else:
        silent = sorted(f for f, ok in flowing.items() if not ok)
        alive = sorted(f for f, ok in flowing.items() if ok)
    if len(flowing) >= 2 and silent and alive:
        axis_c = "family-specific"
        scope = f"{silent[0].upper()}-ONLY"
        c_note = f"silent on {', '.join(silent)} while {', '.join(alive)} flowed"
    elif len(flowing) >= 2 and silent and not alive:
        axis_c = "family-common"
        scope = "BOTH"
        c_note = "both families were silent, so the fault is not family-specific"
    else:
        axis_c = "n/a"
        scope = "n/a"
        c_note = "no usable family differential: 'how' is not observed"

    return Verdict(
        axis_a="path",
        axis_b=axis_b,
        axis_c=axis_c,
        direction=_direction(path),
        scope=scope,
        notes=[b_note, c_note],
    )


def _direction(path: PathEvidence) -> str:
    """Which leg was silent, and only if that leg was observed.

    `uplink_observed`/`downlink_observed` are about *arrival*, not about reachability: an echo that
    never came back is downlink evidence even when the request clearly arrived.
    """
    up, down = path.uplink_observed, path.downlink_observed
    if up is False and down is False:
        return "both-silent"
    if up is False:
        return "uplink-silent"
    if down is False:
        return "downlink-silent"
    if up is True and down is True:
        return "unknown"
    return "unknown"
