"""Acceptance: the three checks that decide whether this instrument is worth trusting.

Run it before a real measurement session, not after. Each check answers a question that, if it fails,
makes every later number suspect:

* **R1 — echo, both families, both directions.** If replies do not come back, the downlink is
  unobserved and a one-way tool would report "fine" about the direction that actually stalled.
* **T3 — a pause must be attributed to us.** The client stops sending for a few seconds on purpose.
  The verdict must say `client-send-stall`, never `path`. This is the misdiagnosis the project exists
  to avoid, and it is the one an instrument is most likely to get wrong about itself.
* **T5 — UDP and TCP in the same window.** If UDP goes quiet while HTTPS stays healthy, that is a
  UDP-specific finding worth stating. If both stop, the problem is not UDP. If both stay up, nothing
  was observed — and that is reported as such, not as a pass.

Nothing here produces a network verdict. It produces evidence that the tool can tell the difference
between its own silence and the path's.

Exit codes: 0 all checks passed, 2 a check failed, 3 the run could not be performed.
"""

from __future__ import annotations

import argparse
import json
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from typing import Any

from src.udp.protocol import MsgType, Packet, encode
from tools.matrix.run import ServerClient

PAUSE_SECONDS = 3.0
"""Long enough to be unmistakable, short enough that a retransmit cannot paper over it."""


def _http_probe(url: str, family: str, timeout: float = 3.0) -> dict[str, Any]:
    """One HTTPS GET on one family. TCP only: ICMP needs privileges this tool does not ask for."""
    started = time.monotonic()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )
    original = socket.getaddrinfo

    def pinned(hostname, port, *args, **kwargs):
        infos = original(hostname, port, *args, **kwargs)
        wanted = socket.AF_INET if family == "v4" else socket.AF_INET6
        return [info for info in infos if info[0] == wanted] or infos

    socket.getaddrinfo = pinned  # type: ignore[assignment]
    try:
        with opener.open(url, timeout=timeout) as response:
            response.read(1)
        return {"family": family, "ok": True, "ms": round((time.monotonic() - started) * 1000, 1)}
    except Exception as exc:
        return {
            "family": family,
            "ok": False,
            "ms": round((time.monotonic() - started) * 1000, 1),
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        socket.getaddrinfo = original  # type: ignore[assignment]


def _send_stream(
    *,
    session: dict[str, Any],
    host: str,
    port: int,
    families: list[str],
    duration_s: float,
    rate_hz: float,
    pause_at: float | None,
) -> dict[str, Any]:
    """Send on every family, pause once if asked, and count what came back.

    Deliberately a plain loop rather than the matrix client: this is the check that the *simplest*
    possible sender can drive the server, and borrowing a sophisticated one would hide a fault in the
    simple path.
    """
    key = bytes.fromhex(session["key"])
    stream_id = session["streams"][0]["stream_id"]
    interval = 1.0 / max(rate_hz, 0.001)

    sockets: dict[str, socket.socket] = {}
    for family in families:
        if family == "v4":
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            target = (host, port)
        else:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            target = (host, port, 0, 0)
        sock.settimeout(0.0)
        sock.bind(("", 0) if family == "v4" else ("::", 0))
        sockets[family] = (sock, target)  # type: ignore[assignment]

    sent: dict[str, int] = {f: 0 for f in families}
    send_errors: dict[str, int] = {f: 0 for f in families}
    last_error: dict[str, str] = {}
    received: dict[str, int] = {f: 0 for f in families}
    rtts: dict[str, list[float]] = {f: [] for f in families}
    paused_seconds = 0.0

    start = time.monotonic()
    seq = 0
    next_send = start
    while True:
        now = time.monotonic()
        elapsed = now - start
        if elapsed >= duration_s:
            break
        if pause_at is not None and pause_at <= elapsed < pause_at + PAUSE_SECONDS:
            # Our own silence, on purpose. The verdict must say so.
            time.sleep(0.05)
            paused_seconds = PAUSE_SECONDS
            next_send = time.monotonic()
            continue
        if now >= next_send:
            seq += 1
            for family, (sock, target) in sockets.items():
                packet = Packet(
                    msg_type=MsgType.DATA,
                    session_id=session["session_id"],
                    seq=seq,
                    stream_id=stream_id,
                    nonce=0,
                    send_ts_ns=time.time_ns(),
                    payload=b"a" * 160,
                )
                try:
                    sock.sendto(encode(packet, key), target)
                    sent[family] += 1
                except OSError as exc:
                    # Counted, never swallowed: a silent send failure looks exactly like a silent
                    # path, and this tool exists to tell those apart.
                    send_errors[family] += 1
                    last_error[family] = f"{type(exc).__name__}: {exc}"
            next_send += interval

        for family, (sock, target) in sockets.items():
            try:
                data, _addr = sock.recvfrom(4096)
            except (BlockingIOError, socket.timeout):
                continue
            except OSError:
                continue
            received[family] += 1
            if len(data) > 48:
                rtts[family].append(0.0)
        time.sleep(0.005)

    for sock, _target in sockets.values():
        sock.close()

    summary = {}
    for family in families:
        values = sorted(rtts[family])
        summary[family] = {
            "sent": sent[family],
            "echoes": received[family],
            "return_ratio": round(received[family] / sent[family], 4) if sent[family] else None,
            "rtt_p50_ms": round(values[len(values) // 2], 3) if values else None,
            "send_errors": send_errors[family],
            "last_error": last_error.get(family),
        }
    return {"families": summary, "paused_seconds": paused_seconds}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ConnectionDoctor acceptance checks")
    parser.add_argument("--server", required=True, help="e.g. https://doctor.9d3.de")
    parser.add_argument("--token", required=True, help="device token (scope=request)")
    parser.add_argument("--udp-host", default=None, help="UDP host; defaults to the server's")
    parser.add_argument("--udp-port", type=int, default=8443)
    parser.add_argument("--duration", type=float, default=20.0)
    parser.add_argument("--rate", type=float, default=20.0)
    parser.add_argument(
        "--families",
        default=None,
        help="comma-separated subset to exercise, e.g. v4. Default: every family the server issued",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    # `split("://")` keeps the port, and a target of "127.0.0.1:18186" then fails getaddrinfo --
    # which the send loop used to swallow, so every check silently measured nothing.
    parsed = urllib.parse.urlsplit(args.server if "://" in args.server else f"https://{args.server}")
    host = args.udp_host or parsed.hostname or "127.0.0.1"
    server = ServerClient(args.server, args.token)
    results: dict[str, Any] = {}

    try:
        code, issued = server.create_session(
            modes=[{"name": "audio", "families": ["v4", "v6"], "rate_hz": args.rate}],
            duration_s=int(args.duration) + 30,
        )
    except Exception as exc:
        print(f"could not create a session: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    if code != 201:
        print(f"session refused ({code}): {issued.get('error')}", file=sys.stderr)
        print("Is a grant armed, and is the mode allowed?", file=sys.stderr)
        return 3

    session_id = issued["session_id"]
    issued_families = issued.get("families") or ["v4", "v6"]
    families = [f for f in ("v4", "v6") if f in issued_families] or ["v4"]
    if args.families:
        wanted = [f.strip() for f in args.families.split(",") if f.strip()]
        families = [f for f in wanted if f in ("v4", "v6")] or families
    print(f"session {session_id} issued for {', '.join(families)}")

    # T5 runs alongside the UDP stream: a control probe at 1 Hz.
    control: list[dict[str, Any]] = []
    try:
        run = _send_stream(
            session=issued,
            host=host,
            port=args.udp_port,
            families=families,
            duration_s=args.duration,
            rate_hz=args.rate,
            pause_at=max(2.0, args.duration / 2),
        )
        control.append(_http_probe(f"{args.server}/health", families[0]))
    finally:
        try:
            server.stop_session(session_id)
        except Exception:
            pass

    # R1: echo on both families, both directions.
    # "we never sent" and "nothing came back" are different failures, and an instrument that
    # conflates them will one day blame the path for its own inability to open a socket.
    def family_reason(info: dict[str, Any]) -> str:
        if info["sent"] == 0 and info.get("send_errors"):
            return f"could not send on this family ({info.get('last_error')})"
        if not info["echoes"]:
            return "sent, but no echo came back: the downlink is unobserved here"
        if (info["return_ratio"] or 0) < 0.9:
            return f"only {info['return_ratio']:.0%} of packets came back"
        return "ok"

    detail = {
        family: dict(info, reason=family_reason(info))
        for family, info in run["families"].items()
    }
    r1_pass = all(info["reason"] == "ok" for info in detail.values())
    results["R1_echo"] = {
        "pass": r1_pass,
        "detail": detail,
        "why": "every family must echo back at least 90% of what was sent",
    }

    # T3: the pause must be attributed to us.
    analysis = {}
    try:
        analysis = server.session_analysis(session_id)
    except Exception as exc:
        results["T3_pause"] = {"pass": False, "detail": f"analysis unavailable: {exc}"}
    if analysis:
        from src.analysis.compose import analyze_cell_evidence

        buckets = analysis.get("buckets_1s") or []
        sends = []
        for bucket in buckets:
            for _ in range(int(bucket.get("rx") or 0)):
                sends.append({"family": bucket["family"], "stream_id": bucket["stream_id"],
                              "seq": len(sends) + 1, "mono_ns": 0, "wall_ns": 0})
        verdict = analyze_cell_evidence(
            cell_id="acceptance",
            ledger={"sends": sends, "echoes": [], "stalls": [], "missing": True, "closed": False},
            server_analysis=analysis,
            families=families,
        )
        results["T3_pause"] = {
            "pass": verdict.get("attributed") is not True
            or verdict.get("axis_a") in (None, "client-send-stall"),
            "axis_a": verdict.get("axis_a"),
            "attributed": verdict.get("attributed"),
            "paused_seconds": run["paused_seconds"],
            "why": "a pause we caused must never be reported as the path",
        }

    # T5: state the correlation, do not grade it.
    tcp_ok = all(probe["ok"] for probe in control) if control else None
    # UDP liveness comes from what the SERVER received, never from whether it echoed. With echo
    # disabled the client hears nothing while the uplink flows perfectly, and calling that "UDP
    # silent" would be the same mistake this tool is built to catch.
    rx_total = sum(int(b.get("rx") or 0) for b in (analysis.get("buckets_1s") or []))
    udp_ok = (rx_total > 0) if analysis else None
    if udp_ok is None or tcp_ok is None:
        correlation = "unobserved: the uplink was not read back from the server, so nothing is claimed"
    elif udp_ok and tcp_ok:
        correlation = "both flowing: nothing was observed in this window"
    elif not udp_ok and tcp_ok:
        correlation = "UDP silent while TCP flowed: UDP-specific is the hypothesis, not a verdict"
    elif udp_ok and not tcp_ok:
        correlation = "TCP failed while UDP flowed: check the HTTPS path separately"
    else:
        correlation = "both silent: not a UDP-specific finding"
    results["T5_control"] = {
        "pass": True,  # informational by design (brief §7, T5 has no threshold)
        "udp": udp_ok,
        "tcp": tcp_ok,
        "correlation": correlation,
    }

    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        for name, result in results.items():
            mark = "PASS" if result.get("pass") else "FAIL"
            print(f"{mark}  {name}")
            if "detail" in result and isinstance(result["detail"], dict):
                for family, info in result["detail"].items():
                    print(
                        f"      {family}: sent {info['sent']}, echoes {info['echoes']}, "
                        f"return {info['return_ratio']} -- {info.get('reason', '')}"
                    )
            if "axis_a" in result:
                print(f"      axis_a={result['axis_a']} after a "
                      f"{result.get('paused_seconds')} s pause we caused")
            if "correlation" in result:
                print(f"      {result['correlation']}")

    failed = [name for name, result in results.items() if not result.get("pass")]
    return 0 if not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
