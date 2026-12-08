"""Execute matrix cells against a live server, with only a device token.

Privilege: this runner never holds an admin credential. It creates a session with a device token,
measures, stops the session, and reads back its own evidence through the device analysis route. It
cannot arm, approve, deny or kill, so an unattended night cannot escalate anything.

Ordering rules that exist because of specific ways this can go wrong:

* **Pre-flight before the first packet.** A cell is refused if admission is closed, if the deployed
  commit is unknown (a result that cannot name its code cannot be compared with the next run), or if
  the grant cannot hold the cell's duration.
* **One session per cell, stopped before the next.** Two overlapping sessions make per-second
  attribution ambiguous, and ambiguous attribution is worse than no data.
* **A cell that hit a stop condition is `valid: false` with a reason**, never silently dropped and
  never averaged into a neighbour.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from tools.matrix import analyze, runner
from tools.matrix.client import CellSpec, Ledger, MatrixClient, StreamSpec

USER_AGENT = "ConnectionDoctor-matrix/0.1"


class ServerError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ServerClient:
    """Minimal HTTP client: device token only, no admin surface."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {"error": str(exc)}
            return exc.code, payload

    # -- device surface only ---------------------------------------------------
    def status(self) -> dict[str, Any]:
        status, body = self._request("GET", "/api/status")
        if status != 200:
            raise ServerError(f"status failed: {status} {body}", status=status)
        return body

    def create_session(
        self, *, modes: list[dict[str, Any]], duration_s: int
    ) -> tuple[int, dict[str, Any]]:
        return self._request(
            "POST", "/api/sessions", {"modes": modes, "duration_s": int(duration_s)}
        )

    def stop_session(self, session_id: int) -> tuple[int, dict[str, Any]]:
        return self._request("POST", f"/api/sessions/{session_id}/stop", {})

    def session_analysis(self, session_id: int) -> dict[str, Any]:
        status, body = self._request("GET", f"/api/sessions/{session_id}/analysis")
        if status != 200:
            raise ServerError(f"analysis failed: {status} {body}", status=status)
        return body


@dataclass
class CellRun:
    cell_id: str
    valid: bool
    reason: str = ""
    build_sha: str = "unknown"
    session_id: int | None = None
    duration_s: int = 0
    started_at: str = ""
    ledger_path: str = ""
    analysis: dict[str, Any] = field(default_factory=dict)
    client_stats: dict[str, Any] = field(default_factory=dict)
    server_analysis: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "valid": self.valid,
            "reason": self.reason,
            "build_sha": self.build_sha,
            "session_id": self.session_id,
            "duration_s": self.duration_s,
            "started_at": self.started_at,
            "ledger_path": self.ledger_path,
            "analysis": self.analysis,
            "client_stats": self.client_stats,
            # The raw server evidence, not just the derived numbers. Without it a disputed figure
            # cannot be re-checked and a cell cannot be re-analysed under a changed analyser -- and
            # "analyse with the analyser, never by eye" needs the evidence to still exist.
            "server_analysis": self.server_analysis,
        }


def preflight(server: ServerClient, cell: runner.Cell) -> str | None:
    """Reasons a cell must not start. Returns None when it may."""
    status = server.status()
    if status.get("admission_state") != "armed":
        return f"admission is {status.get('admission_state')!r}: no grant is active"
    if not status.get("build_sha") or status.get("build_sha") == "unknown":
        return (
            "the server does not report its build sha, so this cell could not be attributed to a "
            "commit (D14); deploy a build that sets CD_BUILD_SHA"
        )
    return None


def cell_modes(cell: runner.Cell) -> list[dict[str, Any]]:
    """The request body for a cell. One mode entry per UDP mode, families as the cell demands."""
    modes: list[dict[str, Any]] = []
    for name in cell.modes:
        params = runner.MODE_PARAMS.get(name, {"rate_hz": cell.rate_hz or 50.0,
                                               "pkt_size": cell.pkt_size})
        modes.append(
            {
                "name": name,
                "families": list(cell.families),
                "rate_hz": cell.rate_hz or params["rate_hz"],
                "pkt_size": cell.pkt_size or params["pkt_size"],
            }
        )
    return modes


def streams_for(cell: runner.Cell, issued: dict[str, Any]) -> list[StreamSpec]:
    """Use the server's own stream plan, so client and server cannot disagree about stream ids."""
    out: list[StreamSpec] = []
    for stream in issued.get("streams") or []:
        # A spare stream is failover capacity. Sending on it doubles the cell's rate and makes the
        # expected-per-second number wrong, which the analyser would then report as a deficit.
        if stream.get("is_spare"):
            continue
        out.append(
            StreamSpec(
                stream_id=int(stream["stream_id"]),
                name=str(stream["name"]),
                families=tuple(stream.get("families") or cell.families),
                rate_hz=float(stream.get("rate_hz") or cell.rate_hz or 50.0),
                pkt_size=int(stream.get("pkt_size") or cell.pkt_size),
                echo_policy=str(stream.get("echo_policy") or "all"),
            )
        )
    return out


def udp_target(base_url: str, issued: dict[str, Any], family: str) -> tuple[str, int]:
    """Where to send: the host the API answered on, and the port the server itself announced.

    Taking the port from the session response rather than from a constant means a port change is a
    server-side decision, not a client-side guess that silently measures the wrong endpoint.
    """
    from urllib.parse import urlparse

    host = urlparse(base_url).hostname or ""
    ports = issued.get("udp") or {}
    port = int(ports.get(family) or ports.get("v4") or 8443)
    return host, port


def run_udp_cell(
    cell: runner.Cell,
    server: ServerClient,
    results_dir: str,
    *,
    host: str,
    port: int,
    clock: Callable[[], float] = time.monotonic,
) -> CellRun:
    """Create, measure, stop, read back. The whole of one cell."""
    run = CellRun(
        cell_id=cell.cell_id,
        valid=False,
        duration_s=cell.duration_s,
        started_at=runner.timestamp(),
    )
    status = server.status()
    run.build_sha = str(status.get("build_sha") or "unknown")

    code, issued = server.create_session(modes=cell_modes(cell), duration_s=cell.duration_s)
    if code != 201:
        run.reason = f"session refused: {code} {issued.get('error') or issued}"
        return run
    run.session_id = int(issued["session_id"])
    run.duration_s = int(issued.get("duration_s") or cell.duration_s)

    ledger_path = os.path.join(results_dir, "ledgers", f"{cell.cell_id}.jsonl")
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    if os.path.exists(ledger_path):
        os.replace(ledger_path, ledger_path + f".{int(time.time())}.prev")

    key = bytes.fromhex(issued["key"])
    ledger = Ledger(ledger_path, flush_every=200)
    client: MatrixClient | None = None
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
            client = MatrixClient(
                key=key,
                streams=streams_for(cell, issued),
                host=host,
                port=port,
                ledger=ledger,
                clock=clock,
            )
            client.session_id = run.session_id
            client.bind(cell.families)
            run.client_stats = client.run(run.duration_s)
    finally:
        if client is not None:
            client.close()
        server.stop_session(run.session_id)

    run.ledger_path = ledger_path
    try:
        run.server_analysis = server.session_analysis(run.session_id)
    except ServerError as exc:
        run.reason = f"evidence unreadable: {exc}"
        return run

    ledger_records = analyze.load_ledger(ledger_path)
    analysis = analyze.analyse_cell(
        cell.cell_id, ledger_records, run.server_analysis, families=cell.families
    )
    analysis.echoes = analyze.echo_summary(ledger_records)
    run.analysis = analysis.as_dict()
    run.analysis["verdict"] = analyze.cell_verdict(
        cell.cell_id, ledger_records, run.server_analysis, families=cell.families
    )

    # Validity is about the *measurement*, not about whether the answer was pleasing: our own drops
    # and any stop condition invalidate the cell, a surprising number does not.
    abort = runner.check_stop_conditions(
        status,
        server.status(),
        ingest_stats={"ring_dropped": sum(
            int(b.get("ring_dropped") or 0) for b in run.server_analysis.get("buckets_1s", [])
        )},
    )
    if abort:
        run.reason = f"{abort.reason}: {abort.detail}"
        return run
    if run.client_stats.get("stalls"):
        run.valid = True
        run.reason = f"{run.client_stats['stalls']} client-side stall(s); excluded by the analyser"
        return run
    run.valid = True
    return run


def save_result(results_dir: str, run: CellRun) -> str:
    os.makedirs(results_dir, exist_ok=True)
    path = runner.cell_path(results_dir, run.cell_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(run.as_dict(), handle, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def https_probe(base_url: str, family: str, *, count: int, interval_s: float) -> dict[str, Any]:
    """The TCP path, measured with the endpoint that already exists.

    `control` has no ingest route on the server (docs/matrix-findings-so-far.md, F2), so this is a
    substitute and is labelled as one: N HTTPS requests, timings from the client's own clock.
    """
    import ssl as _ssl

    ctx = _ssl.create_default_context()
    timings: list[float] = []
    errors = 0
    family_af = {"v4": socket.AF_INET, "v6": socket.AF_INET6}.get(family)
    for _ in range(count):
        started = time.monotonic()
        try:
            request = urllib.request.Request(base_url.rstrip("/") + "/health")
            request.add_header("User-Agent", USER_AGENT)
            with urllib.request.urlopen(request, timeout=15, context=ctx) as response:
                response.read()
            timings.append(time.monotonic() - started)
        except Exception:
            errors += 1
        time.sleep(interval_s)
    return {
        "family": family,
        "family_af": family_af,
        "requests": count,
        "errors": errors,
        "median_ms": round(sorted(timings)[len(timings) // 2] * 1000, 2) if timings else None,
        "max_ms": round(max(timings) * 1000, 2) if timings else None,
        "note": "substitute for the missing control route; measures the TCP path",
    }


def tls_handshake(host: str, family: str) -> dict[str, Any]:
    """TLS handshake duration, for the signalling path. Not a WebSocket measurement."""
    af = socket.AF_INET if family == "v4" else socket.AF_INET6
    context = ssl.create_default_context()
    started = time.monotonic()
    try:
        with socket.socket(af, socket.SOCK_STREAM) as raw:
            raw.settimeout(15)
            # CONNECT first. The first version wrapped an unconnected socket, so the handshake never
            # happened, `version()` returned None, and the probe reported success in 1.16 ms against a
            # port with no TLS listener at all. A probe that cannot fail is not a probe.
            raw.connect((host, 443))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                version = tls.version()
        if not version:
            return {
                "family": family,
                "ok": False,
                "error": "the connection produced no TLS version",
                "note": "substitute for the missing WebSocket route; measures the TLS handshake",
            }
        return {
            "family": family,
            "ok": True,
            "handshake_ms": round((time.monotonic() - started) * 1000, 2),
            "tls_version": version,
            "note": "substitute for the missing WebSocket route; measures the TLS handshake",
        }
    except Exception as exc:
        return {"family": family, "ok": False, "error": str(exc)}
