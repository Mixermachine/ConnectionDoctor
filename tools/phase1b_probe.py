"""Phase 1b probe: prove the transport before any analysis is built on it.

Run from the **owner's LAN** -- the whole point is the client's own path, not a datacentre's.

    python tools/phase1b_probe.py --server https://doctor.9d3.de --token <device-token> --pause 120

What it establishes, in the order that matters:

1. HTTPS works on **both** families with a valid certificate (a v4-only ingress would silently
   remove half the instrument).
2. A UDP datagram actually **arrives**, per family, and the server reports the tuple it observed.
3. That tuple is **unchanged after a pause** -- the T3 question. A changed source port after 120 s of
   silence is a CGNAT mapping expiry, and it is a *finding*, not a probe failure.
4. Whether the observed v4 address is a **shared/CGNAT** address and v6 a native prefix. That contrast
   is hypothesis H1, so it is recorded verbatim rather than summarised.

Exit code: 0 = transport proven, 2 = proven with deviations (recorded, not fatal), 1 = failed.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

ROOT = None  # deliberately not importing the server package: the probe runs beside the source tree


# --------------------------------------------------------------------------------------
# HTTP helpers (stdlib only, so the probe has no install step on the field machine)
# --------------------------------------------------------------------------------------

def http(url: str, method: str = "GET", body: dict | None = None, token: str | None = None,
         family: int | None = None, timeout: float = 15.0) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    context = ssl.create_default_context()
    if family is not None:
        # Pin the address family for this one request: the host has two A/AAAA records and the
        # default stack would follow whichever wins, which is exactly the thing being measured.
        original = socket.getaddrinfo

        def one_family(host, port, *args, **kwargs):
            return [
                info
                for info in original(host, port, *args, **kwargs)
                if info[0] == family
            ]

        socket.getaddrinfo = one_family  # type: ignore[assignment]
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            raw = response.read().decode()
            return response.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw}
    finally:
        if family is not None:
            socket.getaddrinfo = original  # type: ignore[assignment]


def cert_info(host: str, port: int = 443) -> dict:
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=10) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            cert = tls.getpeercert()
    return {
        "not_after": cert.get("notAfter"),
        "issuer": dict(x[0] for x in cert.get("issuer", ())),
        "subject": dict(x[0] for x in cert.get("subject", ())),
        "san": [value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"],
    }


# --------------------------------------------------------------------------------------
# Address classification: the point of the v4/v6 contrast
# --------------------------------------------------------------------------------------

def classify(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "unparseable"
    if ip.version == 4:
        # 100.64.0.0/10 is the CGNAT range; 10/8, 172.16/12, 192.168/16 are private (would mean the
        # packet was SNATed somewhere we do not control).
        if ip in ipaddress.ip_network("100.64.0.0/10"):
            return "cgnat-shared (100.64/10)"
        if ip.is_private:
            return "private/RFC1918 -- SNAT in the path"
        return "public v4"
    if ip.is_private:
        return "private v6 (ULA)"
    return "global v6 (native prefix)"


def resolve(host: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"v4": [], "v6": []}
    for family, key in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        try:
            infos = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)
        except socket.gaierror:
            continue
        found[key] = sorted({info[4][0] for info in infos})
    return found


# --------------------------------------------------------------------------------------
# UDP
# --------------------------------------------------------------------------------------

def udp_socket(family: int) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.settimeout(5.0)
    return sock


def send_burst(sock: socket.socket, target: str, port: int, count: int, rate_hz: float = 50.0,
               payload: bytes = b"probe"):
    interval = 1.0 / rate_hz
    for _ in range(count):
        sock.sendto(payload, (target, port))
        time.sleep(interval)


def _emit(line: str) -> None:
    """Print ASCII-safely; the Windows console encoding must not be able to kill the probe."""
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 1b external reachability probe")
    parser.add_argument(
        "--server",
        help="base URL; defaults to CD_CLIENT_URL, else https://doctor.9d3.de",
    )
    parser.add_argument(
        "--token", help="device token (scope=request); defaults to CD_DEVICE_TOKEN from .env"
    )
    parser.add_argument("--pause", type=float, default=120.0,
                        help="seconds of silence for the mapping-survival test")
    parser.add_argument("--burst", type=int, default=25)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    # Local client config from .env in the working directory: CD_CLIENT_URL, CD_DEVICE_TOKEN.
    # Never logged. An exported variable or an explicit flag still wins.
    try:
        from dotenv import load_dotenv

        load_dotenv(".env")
    except ImportError:
        pass
    if not args.server:
        import os as _os

        args.server = _os.environ.get("CD_CLIENT_URL") or "https://doctor.9d3.de"
    if not args.token:
        import os as _os

        args.token = _os.environ.get("CD_DEVICE_TOKEN")
    if not args.token:
        parser.error("no device token: paste it as CD_DEVICE_TOKEN in .env, or pass --token")

    host = args.server.split("//", 1)[-1].split("/", 1)[0].split(":")[0]
    base = args.server.rstrip("/")
    report: dict = {"server": base, "host": host, "checks": {}, "deviations": []}

    def check(name: str, ok: bool, detail: str = "") -> bool:
        report["checks"][name] = {"ok": ok, "detail": detail}
        if not args.json:
            _emit(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
        return ok

    def deviation(text: str) -> None:
        report["deviations"].append(text)
        if not args.json:
            _emit(f"[NOTE] {text}")

    # 1. dual-stack DNS + HTTPS ------------------------------------------------
    addresses = resolve(host)
    report["addresses"] = addresses
    check("AAAA record exists", bool(addresses["v6"]), ", ".join(addresses["v6"]) or "none")
    check("A record exists", bool(addresses["v4"]), ", ".join(addresses["v4"]) or "none")

    for family, key in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        if not addresses[key]:
            check(f"HTTPS over {key}", False, "no address")
            continue
        try:
            status, payload = http(base + "/health", family=family)
            check(f"HTTPS over {key} -> /health", status == 200, f"status={status}")
        except (OSError, ssl.SSLError) as exc:
            check(f"HTTPS over {key} -> /health", False, str(exc))

    try:
        info = cert_info(host)
        report["certificate"] = info
        check("certificate is valid for the host", host in info["san"], f"san={info['san']}")
        check("certificate chain verified", True, f"expires {info['not_after']}")
    except (OSError, ssl.SSLError) as exc:
        check("certificate", False, str(exc))

    # 2. session ---------------------------------------------------------------
    status, body = http(base + "/api/sessions", "POST",
                        {"modes": [{"name": "audio", "families": ["v4", "v6"]}],
                         "duration_s": int(args.pause) + 120},
                        token=args.token)
    if status not in (200, 201):
        check("session issued", False, f"status={status} {body}")
        return emit(report, args.json, 1)
    if status == 202:
        check("session issued", False, "server is armed but requires approval -- approve the request "
                                       "and re-run with the same request_id")
        report["pending_request"] = body
        return emit(report, args.json, 1)

    session_id = body["session_id"]
    udp_port = body["udp"]["v4"]
    stream = next(s for s in body["streams"] if s["name"] == "audio" and not s["is_spare"])
    check("session issued", True, f"{session_id:016x}, stream {stream['stream_id']}, udp/{udp_port}")

    # The probe sends raw filler: it is testing arrival and source tuple, not the MAC path (that is
    # covered by the server suite). Unauthenticated datagrams are counted and dropped, which would
    # confound "did it arrive" -- so this probe asserts on the server's own reported counters.
    import hashlib
    import hmac
    import struct

    key = bytes.fromhex(body["key"])

    def build(seq: int) -> bytes:
        head = struct.pack(
            "<4sBBHQIHHQ", b"CDR1", 1, 1, 0, session_id, seq, stream["stream_id"],
            seq % 65536, time.time_ns(),
        )
        payload = b"p" * 160
        mac = hmac.new(key, head + payload, hashlib.sha256).digest()[:8]
        return head + mac + payload

    # 3. arrivals per family ---------------------------------------------------
    #
    # ONE socket per family, held open across the pause. This is the whole point: a real client keeps
    # its socket, so a changed source port at the server means the *path* remapped the mapping. Opening
    # a second socket (which is what a naive probe does) changes the port by construction and would
    # report a CGNAT expiry that never happened.
    sockets: dict[str, socket.socket] = {}
    local_before: dict[str, int] = {}
    for family, key_name in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        if not addresses[key_name]:
            continue
        sock = udp_socket(family)
        sockets[key_name] = sock
        try:
            for seq in range(args.burst):
                sock.sendto(build(seq), (addresses[key_name][0], udp_port))
                time.sleep(1 / 50)
            local_before[key_name] = sock.getsockname()[1]
        except OSError as exc:
            check(f"UDP send over {key_name}", False, str(exc))

    time.sleep(2.0)
    status, detail = http(base + f"/api/sessions/{session_id}", token=args.token)
    observed_before = {
        row["family"]: row
        for row in (detail.get("observed", {}) or {}).get("streams", [])
        if row["stream_id"] == stream["stream_id"]
    }
    report["observed_after_first_burst"] = list(observed_before.values())
    report["local_ports_before_pause"] = local_before

    for key_name in sockets:
        row = observed_before.get(key_name)
        arrived = bool(row and row["rx_total"])
        check(
            f"UDP arrives over {key_name}",
            arrived,
            (f"rx={row['rx_total']} from {row['pinned']['src_ip']}:{row['pinned']['src_port']}"
             if arrived and row.get("pinned") else "nothing observed"),
        )
        if arrived and row.get("pinned"):
            observed = row["pinned"]["src_ip"]
            report["checks"][f"UDP arrives over {key_name}"]["path_class"] = classify(observed)
            deviation(f"{key_name} observed source {observed}: {classify(observed)}")

    if not any(row.get("rx_total") for row in observed_before.values()):
        for sock in sockets.values():
            sock.close()
        deviation("no UDP arrived on either family -- check the host firewall rule for this port "
                  "before concluding anything about the path")
        return emit(report, args.json, 1)

    # 4. mapping survival after a pause, on the same sockets -------------------
    if not args.json:
        print(f"[....] pausing {args.pause:g}s to test CGNAT mapping survival "
              f"(sockets held open, local ports {local_before})")
    time.sleep(args.pause)

    local_after: dict[str, int] = {}
    for key_name, sock in sockets.items():
        try:
            for seq in range(1000, 1000 + args.burst):
                sock.sendto(build(seq), (addresses[key_name][0], udp_port))
                time.sleep(1 / 50)
            local_after[key_name] = sock.getsockname()[1]
        except OSError as exc:
            check(f"UDP send after the pause over {key_name}", False, str(exc))
        finally:
            sock.close()
    report["local_ports_after_pause"] = local_after

    time.sleep(2.0)
    status, detail = http(base + f"/api/sessions/{session_id}", token=args.token)
    observed_after = {
        row["family"]: row
        for row in (detail.get("observed", {}) or {}).get("streams", [])
        if row["stream_id"] == stream["stream_id"]
    }
    report["observed_after_pause"] = list(observed_after.values())

    for key_name, port_before in local_before.items():
        row = observed_after.get(key_name)
        port_after = local_after.get(key_name)
        check(
            f"{key_name} socket kept its local port",
            port_after == port_before,
            f"{port_before} -> {port_after} (this is what makes the next check meaningful)",
        )
        if row is None or not row.get("rx_total"):
            check(f"{key_name} mapping survives the pause", False, "no packet after the pause")
            continue
        source_changes = row["pinned"]["source_change"] if row.get("pinned") else None
        survived = bool(row.get("pinned")) and source_changes == 0
        check(
            f"{key_name} mapping survives the pause",
            survived,
            (f"server saw the original tuple, no source change"
             if survived else
             f"server counted {source_changes} source change(s) while our local port was unchanged"),
        )
        if not survived:
            deviation(
                f"{key_name}: the path remapped the source tuple across {args.pause:g}s of silence "
                "even though the client socket was unchanged. That is a NAT/CGNAT binding expiry -- "
                "hypothesis H1, and a finding rather than a probe failure."
            )

    http(base + f"/api/sessions/{session_id}/stop", "POST", {}, token=args.token)

    failed = [name for name, result in report["checks"].items() if not result["ok"]]
    if failed:
        return emit(report, args.json, 1)
    return emit(report, args.json, 2 if report["deviations"] else 0)


def emit(report: dict, as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _emit("")
        verdict = {0: "TRANSPORT PROVEN", 1: "FAILED", 2: "PROVEN WITH DEVIATIONS"}[code]
        print(f"{verdict}")
        for note in report["deviations"]:
            print(f"  - {note}")
        print("\nRecord this output in docs/gate-phase1b.md; deviations are recorded, never papered "
              "over.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
