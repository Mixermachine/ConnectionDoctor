"""Command line for the matrix: run cells, or render a report from stored results.

Kept separate from ``run.py`` so that "how a cell is executed" and "how a night is driven" can be
read independently. The CLI holds only a device token; it has no admin surface, and every refusal
from the server is printed rather than retried.
"""

from __future__ import annotations

import argparse
import os
import threading
import time
from typing import Any, Callable

from tools.matrix import analyze, runner
from tools.matrix.client import Ledger, MatrixClient, StreamSpec
from tools.matrix.run import (
    CellRun,
    ServerClient,
    ServerError,
    cell_modes,
    https_probe,
    preflight,
    save_result,
    streams_for,
    tls_handshake,
    udp_target,
)


def _echo_counters(server: ServerClient) -> dict[str, int]:
    """Echo health from /api/status. Absent counters read as 0, never as healthy."""
    try:
        status = server.status()
    except Exception:
        return {}
    receiver = ((status.get("components") or {}).get("receive") or {}).get("receiver") or {}
    echo = receiver.get("echo") or {}
    writer = ((status.get("components") or {}).get("writer") or {})
    return {
        "echo_throttled": int(echo.get("echo_throttled") or 0),
        "echo_tx_dropped": int(echo.get("echo_tx_dropped") or 0),
        "writer_dropped": int(writer.get("dropped") or 0),
    }


def _client_for_family(
    *,
    key: bytes,
    streams: list[StreamSpec],
    family: str,
    base_url: str,
    issued: dict[str, Any],
    ledger: Ledger,
    clock: Callable[[], float],
) -> MatrixClient:
    host, port = udp_target(base_url, issued, family)
    scoped = [
        StreamSpec(
            stream_id=s.stream_id,
            name=s.name,
            families=(family,),
            rate_hz=s.rate_hz,
            pkt_size=s.pkt_size,
            echo_policy=s.echo_policy,
        )
        for s in streams
        if family in s.families
    ]
    client = MatrixClient(
        key=key, streams=scoped, host=host, port=port, ledger=ledger, clock=clock
    )
    return client


def run_udp_with_issued(
    cell: runner.Cell,
    server: ServerClient,
    results_dir: str,
    run: CellRun,
    issued: dict[str, Any],
    base_url: str,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> CellRun:
    """Measure with a session the caller already created.

    Split out because the parallel cells create several sessions up front; creating a second session
    inside here would double the session count and break the per-cell attribution.
    """
    run.session_id = int(issued["session_id"])
    run.duration_s = int(issued.get("duration_s") or cell.duration_s)
    ledger_path = os.path.join(results_dir, "ledgers", f"{cell.cell_id}.jsonl")
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    if os.path.exists(ledger_path):
        os.replace(ledger_path, ledger_path + f".{int(time.time())}.prev")

    # Echo health for THIS cell: /api/status counters are process-wide, so the delta across the cell
    # is the only honest attribution. Without it, a throttle we imposed is indistinguishable from a
    # downlink that stopped delivering.
    echo_before = _echo_counters(server)

    key = bytes.fromhex(issued["key"])
    streams = streams_for(cell, issued)
    ledger = Ledger(ledger_path, flush_every=200)
    try:
        with ledger:
            ledger.write(
                {
                    "t": "session",
                    "mono_ns": time.monotonic_ns(),
                    "session_id": run.session_id,
                    "build_sha": run.build_sha,
                    "cell": cell.as_dict(),
                }
            )
            run.client_stats = run_families(
                cell=cell,
                streams=streams,
                key=key,
                issued=issued,
                base_url=base_url,
                ledger=ledger,
                duration_s=run.duration_s,
                clock=clock,
            )
    finally:
        server.stop_session(run.session_id)

    run.ledger_path = ledger_path
    try:
        run.server_analysis = server.session_analysis(run.session_id)
    except ServerError as exc:
        run.reason = f"evidence unreadable: {exc}"
        return run

    echo_after = _echo_counters(server)
    echo_delta = {
        key: max(0, int(echo_after.get(key, 0)) - int(echo_before.get(key, 0)))
        for key in ("echo_throttled", "echo_tx_dropped", "writer_dropped")
    }

    records = analyze.load_ledger(ledger_path)
    analysis = analyze.analyse_cell(
        cell.cell_id, records, run.server_analysis, families=cell.families
    )
    analysis.echoes = analyze.echo_summary(records)
    run.analysis = analysis.as_dict()
    run.analysis["echo_counters"] = echo_delta
    run.analysis["verdict"] = analyze.cell_verdict(
        cell.cell_id, records, run.server_analysis, families=cell.families,
        echo_throttled=echo_delta["echo_throttled"],
        echo_dropped=echo_delta["echo_tx_dropped"],
        writer_dropped=echo_delta["writer_dropped"],
    )

    # Validity is about the measurement being sound, never about the answer being pleasing.
    run.valid = True
    if run.client_stats.get("stalls"):
        run.reason = f"{run.client_stats['stalls']} client-side stall(s); excluded by the analyser"
    return run


def run_families(
    *,
    cell: runner.Cell,
    streams: list[StreamSpec],
    key: bytes,
    issued: dict[str, Any],
    base_url: str,
    ledger: Ledger,
    duration_s: int,
    clock: Callable[[], float],
    factory: Callable[..., MatrixClient] | None = None,
) -> dict[str, Any]:
    """Send every family **at the same time**, and return per-family stats.

    Concurrently is the whole point of a dual cell. The first version looped the families one after
    another, so the second family started at t=duration -- exactly when the session expires. On a
    600 s cell that means v6 traffic would have been rejected in full and the matrix would have
    reported that IPv6 was dead. It is also not what a Teams call does: both families are live
    simultaneously, so measuring them in sequence measures something nobody experiences.
    """
    build = factory or _client_for_family
    results: dict[str, Any] = {}
    errors: list[str] = []
    threads: list[threading.Thread] = []

    def one(family: str) -> None:
        client = None
        try:
            client = build(
                key=key,
                streams=streams,
                family=family,
                base_url=base_url,
                issued=issued,
                ledger=ledger,
                clock=clock,
            )
            client.session_id = int(issued["session_id"])
            client.bind((family,))
            stats = client.run(duration_s)
            results[family] = stats["families"].get(family, {})
            results.setdefault("stalls", 0)
            results["stalls"] += int(stats.get("stalls", 0))
        except Exception as exc:  # one family failing must not hide the other's evidence
            errors.append(f"{family}: {type(exc).__name__}: {exc}")
        finally:
            if client is not None:
                client.close()

    for family in cell.families:
        thread = threading.Thread(target=one, args=(family,), name=f"family-{family}", daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()

    return {
        "per_family": {f: v for f, v in results.items() if f != "stalls"},
        "stalls": int(results.get("stalls", 0)),
        "errors": errors,
    }


def run_parallel_cell(
    cell: runner.Cell,
    server: ServerClient,
    results_dir: str,
    run: CellRun,
    base_url: str,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> CellRun:
    """Several sessions at once, one per lane, so cross-talk has a signature."""
    lanes: list[CellRun] = []
    errors: list[str] = []

    def lane(index: int, families: tuple[str, ...]) -> None:
        try:
            sub = runner.Cell(
                cell_id=f"{cell.cell_id}-lane{index}",
                kind="udp",
                modes=cell.modes,
                families=families,
                duration_s=cell.duration_s,
                rate_hz=cell.rate_hz,
                pkt_size=cell.pkt_size,
            )
            code, issued = server.create_session(
                modes=cell_modes(sub), duration_s=sub.duration_s
            )
            if code != 201:
                errors.append(f"lane{index}: refused {code} {issued.get('error')}")
                return
            sub_run = CellRun(
                cell_id=sub.cell_id,
                valid=False,
                build_sha=run.build_sha,
                duration_s=sub.duration_s,
                started_at=run.started_at,
            )
            lanes.append(
                run_udp_with_issued(sub, server, results_dir, sub_run, issued, base_url,
                                    clock=clock)
            )
        except Exception as exc:  # one lane failing must not take the cell down silently
            errors.append(f"lane{index}: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=lane, args=(i, families), daemon=True)
        for i, families in enumerate(cell.lanes)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    run.analysis = {"lanes": [lane_run.as_dict() for lane_run in lanes], "errors": errors}
    run.valid = not errors and all(lane_run.valid for lane_run in lanes)
    if errors:
        run.reason = "; ".join(errors)
    return run


def run_cell(
    cell: runner.Cell,
    server: ServerClient,
    results_dir: str,
    *,
    base_url: str,
    clock: Callable[[], float] = time.monotonic,
) -> CellRun:
    """Run one cell by kind. Non-UDP kinds need no session, and their results say so."""
    if not cell.runnable:
        return CellRun(
            cell_id=cell.cell_id, valid=False, reason=f"not implemented: {cell.unimplemented}"
        )

    status = server.status()
    run = CellRun(
        cell_id=cell.cell_id,
        valid=False,
        duration_s=cell.duration_s,
        started_at=runner.timestamp(),
        build_sha=str(status.get("build_sha") or "unknown"),
    )

    if cell.kind in ("udp", "parallel"):
        code, issued = server.create_session(modes=cell_modes(cell), duration_s=cell.duration_s)
        if code != 201:
            run.reason = f"session refused: {code} {issued.get('error') or issued}"
            return run
        if cell.kind == "parallel":
            # The first session is the parallel cell's own; close it and let the lanes have theirs.
            server.stop_session(int(issued["session_id"]))
            return run_parallel_cell(cell, server, results_dir, run, base_url, clock=clock)
        return run_udp_with_issued(cell, server, results_dir, run, issued, base_url, clock=clock)

    if cell.kind == "https":
        probes = [
            https_probe(base_url, family, count=max(1, cell.duration_s // 10), interval_s=10.0)
            for family in cell.families
        ]
        run.analysis = {"probes": probes}
        run.valid = all(p["errors"] == 0 for p in probes)
        run.reason = "" if run.valid else "one or more HTTPS probes failed"
        return run

    if cell.kind == "tls":
        from urllib.parse import urlparse

        host = urlparse(base_url).hostname or ""
        handshakes = [tls_handshake(host, family) for family in cell.families]
        run.analysis = {"handshakes": handshakes}
        run.valid = all(h.get("ok") for h in handshakes)
        run.reason = "" if run.valid else "TLS handshake failed on at least one family"
        return run

    run.reason = f"unknown cell kind {cell.kind!r}"
    return run


def render_report(results_dir: str) -> str:
    """docs/matrix-runs.md, from the stored results alone. Reproducible without a server."""
    results = runner.load_results(results_dir)
    if not results:
        return "# Matrix runs\n\nNo cells have been run yet.\n"
    lines = [
        "# Matrix runs",
        "",
        f"{len(results)} cell(s) on disk. Generated from stored JSON; no server access needed.",
        "",
        "| cell | valid | commit | residual deficit | verdict | reason |",
        "|---|---|---|---|---|---|",
    ]
    for cell_id in sorted(results):
        record = results[cell_id]
        analysis = record.get("analysis") or {}
        verdict = analysis.get("verdict") or {}
        if verdict.get("attributed"):
            rendered = (
                f"A:{verdict['axis_a']} B:{verdict['axis_b']} "
                f"C:{verdict['axis_c']} {verdict['direction']}"
            )
        else:
            rendered = verdict.get("reason") or "-"
        lines.append(
            f"| {cell_id} | {'yes' if record.get('valid') else 'NO'} | "
            f"{(record.get('build_sha') or 'unknown')[:7]} | "
            f"{analysis.get('residual_deficit', '-')} | {rendered} | "
            f"{record.get('reason') or ''} |"
        )
    lines += [
        "",
        "A cell is `valid` when the measurement itself was sound: no restart, no writer errors, no "
        "unexplained ring drops, and its commit recorded. A surprising number does not invalidate a "
        "cell; our own faults do.",
        "",
        "Every result is Wi-Fi plus path unless the interface column says otherwise: the client "
        "vantage point is a laptop on WLAN, so no cell can attribute a stall to the WAN alone.",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run ConnectionDoctor matrix cells. Device token only: no admin credential."
    )
    parser.add_argument("--server", default=os.environ.get("CD_CLIENT_URL", ""))
    parser.add_argument("--token", default=os.environ.get("CD_DEVICE_TOKEN", ""))
    parser.add_argument("--results", default="results/matrix")
    parser.add_argument("--duration", type=int, default=runner.DEFAULT_DURATION_S)
    parser.add_argument("--cell", action="append", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)

    if args.report:
        print(render_report(args.results), end="")
        return 0

    cells = runner.expand_matrix(duration_s=args.duration)
    if args.list:
        for cell in cells:
            print(
                f"{cell.cell_id:24s} {cell.kind:9s} {','.join(cell.families):9s} "
                f"{cell.duration_s:4d}s  {cell.notes}"
            )
        for cell in runner.unimplemented_cells():
            print(f"{cell.cell_id:24s} {'none':9s} {'-':9s}    -  NOT IMPLEMENTED: "
                  f"{cell.unimplemented}")
        return 0

    if not args.server:
        parser.error("--server is required (or set CD_CLIENT_URL)")
    if not args.token:
        parser.error("--token is required (or set CD_DEVICE_TOKEN)")

    server = ServerClient(args.server, args.token)
    selected = [c for c in cells if not args.cell or c.cell_id in args.cell]
    if not selected:
        parser.error(f"no cells matched {args.cell}")

    status = server.status()
    current_sha = str(status.get("build_sha") or "unknown")
    print(
        f"server {args.server}  commit {current_sha[:7]}  "
        f"admission {status.get('admission_state')}  uptime {status.get('uptime_s')}s"
    )

    if args.dry_run:
        blocked = 0
        for cell in selected:
            reason = preflight(server, cell)
            print(f"  {cell.cell_id:24s} {'OK' if reason is None else 'BLOCKED: ' + reason}")
            blocked += 1 if reason else 0
        print(f"\n{len(selected)} cell(s), {blocked} blocked")
        return 0 if blocked == 0 else 2

    existing = runner.load_results(args.results)
    ran = 0
    for cell in selected:
        if args.all and runner.next_cell([cell], existing, rerun_stale_sha=current_sha) is None:
            print(f"  {cell.cell_id}: already valid on {current_sha[:7]}, skipped")
            continue
        reason = preflight(server, cell)
        if reason is not None:
            print(f"  {cell.cell_id}: BLOCKED -- {reason}")
            continue
        print(f"  {cell.cell_id}: running {cell.duration_s}s ...", flush=True)
        result = run_cell(cell, server, args.results, base_url=args.server)
        path = save_result(args.results, result)
        existing[cell.cell_id] = result.as_dict()
        ran += 1
        print(f"  {cell.cell_id}: valid={result.valid} {result.reason or ''} -> {path}")
        abort = runner.check_stop_conditions(status, server.status())
        if abort:
            print(f"ABORT: {abort.reason}: {abort.detail}")
            return 3
    print(f"\n{ran} cell(s) run. Report: python -m tools.matrix.cli --report")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
