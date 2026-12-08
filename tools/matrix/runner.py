"""The matrix: which cells exist, in what order, and when to stop.

Composition is deliberately narrower than "all modes × all families", because two of the seven
declared modes have **no server-side counterpart**:

* ``ws``     — no WebSocket endpoint exists in ``src/`` at all.
* ``control`` — ``control_samples`` is a table nobody writes to; there is no ingest route.

Rather than drop them silently (which would let the report imply they were measured) or fake them
(which would be worse), each cell carries a ``kind`` and an unimplemented one is recorded as
``not_implemented`` with the reason. The honest substitutes are real measurements of the same path:

* ``control`` → repeated HTTPS GET /health. That is the **TCP** path, and it is the discriminator
  that matters most: if UDP is throttled while TCP is clean, that is a different diagnosis from a
  path that is broken for everything.
* ``tls``     → a TLS handshake to :443. Measures the handshake path Teams signalling uses.

Everything here is pure data plus small functions, so the schedule can be tested without a network.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

# Mode parameters that the client can actually generate today. `video` is ~1.5 Mbit/s expressed as
# 180 datagrams/s of 1100 B (BULK), which is 205 kB/s on the wire -- close to the server's model of
# 196.9 kB/s, and below the 1200 B datagram ceiling.
MODE_PARAMS: dict[str, dict[str, Any]] = {
    "audio": {"rate_hz": 50.0, "pkt_size": 160, "msg": "data"},
    "video": {"rate_hz": 180.0, "pkt_size": 1100, "msg": "bulk"},
    "soak": {"rate_hz": 1.0, "pkt_size": 160, "msg": "data"},
}

FAMILY_CONFIGS: dict[str, tuple[str, ...]] = {
    "v4": ("v4",),
    "v6": ("v6",),
    "dual": ("v4", "v6"),
}

PRESETS: dict[str, tuple[str, ...]] = {
    "diag": ("audio",),
    "meeting": ("audio", "video"),
    "soak": ("soak",),
}

# Cells that cannot run, with the reason recorded in the result rather than in someone's memory.
NOT_IMPLEMENTED: dict[str, str] = {
    "ws": "no WebSocket endpoint exists in src/; the mode is declared but nothing serves it",
    "control": "control_samples has no ingest route; measured instead as an HTTPS/TCP health probe",
}

DEFAULT_DURATION_S = 600
RATE_PROBE_SECONDS = 120
RATE_PROBE_HZ = 200.0


@dataclass(slots=True)
class Cell:
    cell_id: str
    kind: str  # udp | https | tls | parallel
    modes: tuple[str, ...] = ()
    families: tuple[str, ...] = ("v4", "v6")
    duration_s: int = DEFAULT_DURATION_S
    rate_hz: float | None = None
    pkt_size: int = 160
    notes: str = ""
    unimplemented: str | None = None
    # Parallel cells run several sessions at once; each entry is its own family set.
    lanes: tuple[tuple[str, ...], ...] = ()

    @property
    def runnable(self) -> bool:
        return self.unimplemented is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "kind": self.kind,
            "modes": list(self.modes),
            "families": list(self.families),
            "duration_s": self.duration_s,
            "rate_hz": self.rate_hz,
            "pkt_size": self.pkt_size,
            "notes": self.notes,
            "unimplemented": self.unimplemented,
            "lanes": [list(lane) for lane in self.lanes],
        }


def expand_matrix(duration_s: int = DEFAULT_DURATION_S) -> list[Cell]:
    """The full schedule, in run order: isolation, then presets, then parallelism, then rate.

    Order matters for a different reason than convenience: the cheapest cells run first, so a
    misconfiguration is discovered in two minutes rather than after an hour of a night.
    """
    cells: list[Cell] = []

    # A. Mode isolation -- UDP modes and the two path substitutes, each in three family configs.
    for mode in ("audio", "soak", "video"):
        params = MODE_PARAMS[mode]
        for cfg, families in FAMILY_CONFIGS.items():
            cells.append(
                Cell(
                    cell_id=f"iso-{mode}-{cfg}",
                    kind="udp",
                    modes=(mode,),
                    families=families,
                    duration_s=duration_s,
                    rate_hz=params["rate_hz"],
                    pkt_size=params["pkt_size"],
                    notes=f"isolation: {mode} on {cfg}",
                )
            )
    for cfg, families in FAMILY_CONFIGS.items():
        cells.append(
            Cell(
                cell_id=f"iso-control-{cfg}",
                kind="https",
                modes=("control",),
                families=families,
                duration_s=duration_s,
                notes="TCP path: HTTPS GET /health at 1 Hz (substitute for the missing control route)",
            )
        )
        cells.append(
            Cell(
                cell_id=f"iso-tls-{cfg}",
                kind="tls",
                modes=("ws",),
                families=families,
                duration_s=duration_s,
                notes="TLS handshake path (substitute for the missing WebSocket route)",
            )
        )

    # B. Presets, as a client would actually ask for them.
    #
    # `rate_hz` is left None for multi-mode presets on purpose: taking the maximum across modes applied
    # video's 180 Hz to audio, which the server refuses (audio is capped at 50 Hz). Each mode keeps its
    # own rate from MODE_PARAMS; a preset must not average or maximise across them.
    for preset, modes in PRESETS.items():
        for cfg, families in FAMILY_CONFIGS.items():
            single = modes[0] if len(modes) == 1 else None
            cells.append(
                Cell(
                    cell_id=f"preset-{preset}-{cfg}",
                    kind="udp",
                    modes=modes,
                    families=families,
                    duration_s=duration_s,
                    rate_hz=MODE_PARAMS[single]["rate_hz"] if single else None,
                    pkt_size=MODE_PARAMS[single]["pkt_size"] if single else 160,
                    notes=f"preset {preset}: {', '.join(modes)} on {cfg}",
                )
            )

    # C. Parallelism: the same traffic, N sessions at once. This is where cross-talk would show.
    parallel = [
        ("par-2-split", (("v4",), ("v6",))),
        ("par-2-dual", (("v4", "v6"), ("v4", "v6"))),
        ("par-4-split", (("v4",), ("v6",), ("v4",), ("v6",))),
        ("par-4-dual", (("v4", "v6"),) * 4),
    ]
    for cell_id, lanes in parallel:
        families = tuple(sorted({f for lane in lanes for f in lane}))
        cells.append(
            Cell(
                cell_id=cell_id,
                kind="parallel",
                modes=("audio",),
                families=families,
                duration_s=duration_s,
                rate_hz=MODE_PARAMS["audio"]["rate_hz"],
                pkt_size=MODE_PARAMS["audio"]["pkt_size"],
                notes=f"{len(lanes)} concurrent sessions",
                lanes=lanes,
            )
        )

    # D. Rate probe: the top of the permitted range, not "above nominal audio".
    #
    # Audio is capped at 50 Hz by design (MAX_RATE_HZ_MEDIA) and `load` -- the only other burst mode --
    # never auto-approves, which D5 excluded. Video is capped at 200 Hz (MAX_RATE_HZ_BURST), so the
    # probe runs there. It answers "does anything throttle at the top of the range", which is a
    # narrower question than the original "4x above nominal", and the cell says so.
    for cfg, families in FAMILY_CONFIGS.items():
        cells.append(
            Cell(
                cell_id=f"rate-{cfg}",
                kind="udp",
                modes=("video",),
                families=families,
                duration_s=RATE_PROBE_SECONDS,
                rate_hz=RATE_PROBE_HZ,
                pkt_size=MODE_PARAMS["video"]["pkt_size"],
                notes="200 Hz video for 120 s: the server's burst cap, since audio above 50 Hz is "
                      "refused by design",
            )
        )
    return cells


def unimplemented_cells() -> list[Cell]:
    """The modes we cannot run, as cells, so the report has a row for them."""
    return [
        Cell(
            cell_id=f"unimpl-{mode}",
            kind="none",
            modes=(mode,),
            unimplemented=reason,
            notes=f"{mode} is a declared mode with no server implementation",
        )
        for mode, reason in NOT_IMPLEMENTED.items()
    ]


# ---------------------------------------------------------------------------------------
# Stop conditions (D11)
# ---------------------------------------------------------------------------------------

@dataclass(slots=True)
class Abort:
    reason: str
    detail: str

    def __bool__(self) -> bool:
        return True


def check_stop_conditions(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    ingest_stats: dict[str, Any] | None = None,
) -> Abort | None:
    """Decide whether continuing would poison the remaining cells.

    Each condition is a *different* finding and gets a different sentence: a pod restart is not a
    network event, writer errors are our own loss, and an unexplained ring drop means the number we
    are about to report is wrong.
    """
    uptime_before = float(before.get("uptime_s") or 0.0)
    uptime_after = float(after.get("uptime_s") or 0.0)
    if uptime_after < uptime_before:
        return Abort("pod_restart", f"uptime went {uptime_before:.0f}s -> {uptime_after:.0f}s")

    writer = (after.get("components", {}).get("writer") or {})
    if int(writer.get("errors", 0) or 0) > 0:
        return Abort("writer_errors", f"{writer.get('errors')} writer error(s): our own loss")

    if int(after.get("writer_errors", 0) or 0) > 0:
        return Abort("writer_errors", "writer_errors non-zero in the snapshot")

    if ingest_stats:
        dropped = int(ingest_stats.get("ring_dropped", 0) or 0)
        if dropped > 0:
            return Abort(
                "ring_dropped",
                f"{dropped} datagram(s) dropped in our own ring: the run cannot report path silence",
            )
    return None


def cell_path(results_dir: str, cell_id: str) -> str:
    return os.path.join(results_dir, f"{cell_id}.json")


def load_results(results_dir: str) -> dict[str, dict[str, Any]]:
    """Read every cell result already on disk, so a resumed run never repeats a good cell."""
    out: dict[str, dict[str, Any]] = {}
    if not os.path.isdir(results_dir):
        return out
    for name in sorted(os.listdir(results_dir)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(results_dir, name), encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("cell_id"):
            out[record["cell_id"]] = record
    return out


def next_cell(
    cells: Sequence[Cell],
    results: dict[str, dict[str, Any]],
    *,
    rerun_stale_sha: str | None = None,
) -> Cell | None:
    """First cell that has not been run, or was run against a different commit (D14)."""
    for cell in cells:
        record = results.get(cell.cell_id)
        if record is None:
            return cell
        if record.get("valid") is not True:
            return cell
        if rerun_stale_sha is not None and record.get("build_sha") != rerun_stale_sha:
            return cell
    return None


def summarise(cells: Iterable[Cell]) -> dict[str, Any]:
    cells = list(cells)
    runnable = [c for c in cells if c.runnable]
    return {
        "cells": len(cells),
        "runnable": len(runnable),
        "unimplemented": len(cells) - len(runnable),
        "seconds": sum(c.duration_s for c in runnable),
        "hours": round(sum(c.duration_s for c in runnable) / 3600.0, 2),
        "by_kind": {
            kind: sum(1 for c in runnable if c.kind == kind)
            for kind in sorted({c.kind for c in runnable})
        },
    }


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


StopHook = Callable[[dict[str, Any], dict[str, Any]], Abort | None]
