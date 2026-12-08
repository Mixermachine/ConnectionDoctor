"""Composing a verdict from a finished agent run.

The agent's job is not to produce numbers; it is to produce a *defensible* answer, or none. That means
the same ladder the matrix uses, applied to the agent's own evidence:

1. Server-side buckets say what arrived.
2. The client's send ledger says what was attempted.
3. The clock tracker says whether time itself jumped.
4. `attribute()` decides who was silent, and refuses when the evidence cannot support a claim.

Nothing here re-implements the ladder. If this module and the matrix ever disagree, one of them is
wrong and the difference is a bug -- so both call the same functions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.analysis.compose import analyze_cell_evidence


@dataclass(slots=True)
class RunAnalysis:
    verdict_text: str = ""
    attributed: bool = False
    residual_deficit: int = 0
    per_family: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    provisional: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict_text,
            "attributed": self.attributed,
            "residual_deficit": self.residual_deficit,
            "per_family": self.per_family,
            "notes": self.notes,
            "provisional": self.provisional,
        }


def analyse_run(
    *,
    ledger: dict[str, Any],
    server_analysis: dict[str, Any] | None,
    families: tuple[str, ...],
    stalls: list[dict[str, Any]] | None = None,
) -> RunAnalysis:
    """Run the shared pipeline and return something the verdict file can print."""
    ledger = dict(ledger)
    ledger.setdefault("stalls", list(stalls or []))
    payload = analyze_cell_evidence(
        cell_id="agent-run",
        ledger=ledger,
        server_analysis=server_analysis,
        families=families,
    )
    return RunAnalysis(
        verdict_text=_render(payload),
        attributed=bool(payload.get("attributed")),
        residual_deficit=int(payload.get("residual_deficit") or 0),
        per_family=payload.get("per_family") or {},
        notes=list(payload.get("notes") or []) + ([payload["reason"]] if payload.get("reason") else []),
    )


def _render(payload: dict[str, Any]) -> str:
    """The five-field line, or the refusal. Never an empty string: silence is not an answer."""
    if not payload.get("attributed"):
        return str(payload.get("reason") or "not attributed")
    return (
        f"A:{payload['axis_a']} B:{payload['axis_b']} C:{payload['axis_c']} "
        f"up:{payload['up']} down:{payload['down']} mode:{payload['mode']} scope:{payload['scope']}"
    )
