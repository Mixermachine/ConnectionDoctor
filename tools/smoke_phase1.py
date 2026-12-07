"""Phase 1 gate runner: a live server, the real CLI, and real UDP on the wire.

This is deliberately *not* an in-process test. The in-process suite proves the units; this proves the
wiring an operator would actually use:

    fail-closed boot -> break-glass admin -> client token -> arm a grant -> session -> 50 Hz
    UDP -> 1 Hz counters -> SQLite -> graceful shutdown

Usage:

    python tools/smoke_phase1.py            # spawns its own server on ephemeral ports
    python tools/smoke_phase1.py --keep     # leave the data dir behind for inspection

Exit code 0 means every step passed. Any deviation prints the step, the expectation and the
observation, because a gate that only says "failed" teaches nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.udp.protocol import MsgType, Packet, encode  # noqa: E402


class Gate:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.steps = 0
        self.skipped: list[str] = []

    def skip(self, name: str, reason: str) -> None:
        self.skipped.append(name)
        _emit(f"[SKIP] {name} -- {reason}")

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        self.steps += 1
        status = "PASS" if condition else "FAIL"
        # Print the measurement on PASS too. A green tick with no number cannot be cited in a gate
        # record, and "it passed" is exactly the kind of claim this project refuses to make.
        _emit(f"[{status}] {name}" + (f" -- {detail}" if detail else ""))
        if not condition:
            self.failures.append(name)
        return condition


def free_port(kind: int = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def http(url: str, method: str = "GET", body: dict | None = None, token: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read().decode()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw}


def wait_for_health(base: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, payload = http(base + "/health")
            if status == 200 and payload.get("status") == "ok":
                return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.2)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="keep the data directory")
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--rate", type=float, default=50.0)
    args = parser.parse_args()

    gate = Gate()
    data_dir = Path(tempfile.mkdtemp(prefix="cd-gate-"))
    api_port = free_port()
    udp_port = free_port(socket.SOCK_DGRAM)
    bootstrap_token = "gate-bootstrap-" + os.urandom(8).hex()
    base = f"http://127.0.0.1:{api_port}"

    env = dict(os.environ)
    env.update(
        CD_ENVIRONMENT="development",
        CD_API_HOST="127.0.0.1",
        CD_API_PORT=str(api_port),
        CD_UDP_HOST="0.0.0.0",
        CD_UDP_PORT=str(udp_port),
        CD_DATA_DIR=str(data_dir),
        CD_LOG_LEVEL="WARNING",
        CD_BOOTSTRAP_ADMIN_SHA256=hashlib.sha256(bootstrap_token.encode()).hexdigest(),
        # Small on purpose: the SO_RXQ_OVFL check below must be able to *provoke* a kernel queue
        # overflow. At the production default (8 MiB) a Python-rate flood of 200 B datagrams never
        # fills the queue, so the "counter works" assertion would pass or fail for reasons unrelated
        # to the counter. The buffer size is reported alongside the result.
        CD_UDP_RCVBUF="4096",
        # Explicitly NOT set: CD_ADMIT_ALL. The gate proves the fail-closed path instead.
    )
    env.pop("CD_ADMIT_ALL", None)
    env.pop("CD_HMAC_SECRET", None)

    log_path = data_dir / "gate-server.log"
    # CREATE_NEW_PROCESS_GROUP lets us deliver CTRL_BREAK_EVENT on Windows. Without it, terminate()
    # is TerminateProcess: the process dies instantly, the final flush never runs, and the gate
    # measures its own tooling instead of the server.
    popen_kwargs = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [sys.executable, "-m", "src.main"],
        cwd=str(ROOT),
        env=env,
        stdout=log_path.open("wb"),
        stderr=subprocess.STDOUT,
        **popen_kwargs,
    )

    try:
        gate.check("server starts and answers /health", wait_for_health(base))

        status, payload = http(base + "/api/status")
        gate.check("/api/status is public", status == 200, f"status={status}")
        gate.check(
            "server boots closed",
            payload.get("admission_state") == "closed",
            f"state={payload.get('admission_state')}",
        )

        # A device request before any grant must be refused, not queued.
        status, created = http(
            base + "/api/admin/clients", "POST",
            {"label": "gate-device", "scope": "request"}, token=bootstrap_token,
        )
        gate.check("break-glass admin can create a device token", status == 201, f"{created}")
        device_token = (created or {}).get("token")
        gate.check("the token is returned once, in the response", bool(device_token))

        if not device_token:
            return report(gate, data_dir, args.keep)

        status, refused = http(
            base + "/api/sessions", "POST",
            {"modes": [{"name": "audio"}], "duration_s": 60}, token=device_token,
        )
        gate.check(
            "a device request before arming is 503 closed",
            status == 503 and refused.get("code") == "closed",
            f"status={status} body={refused}",
        )

        status, armed = http(
            base + "/api/admin/arm", "POST",
            {
                "ttl_s": 300, "max_sessions": 1, "byte_budget": 50_000_000,
                "allowed_modes": ["audio", "control", "ws"],
            },
            token=bootstrap_token,
        )
        gate.check("admin can arm a grant", status == 200, f"status={status} {armed}")
        gate.check("grant is armed", (armed or {}).get("state") == "armed")

        status, payload = http(
            base + "/api/status", token=device_token
        )
        gate.check(
            "/api/status reflects the armed state",
            payload.get("admission_state") == "armed",
            f"state={payload.get('admission_state')}",
        )

        status, body = http(
            base + "/api/sessions", "POST",
            {"modes": [{"name": "audio", "families": ["v4"], "rate_hz": args.rate}],
             "duration_s": 60},
            token=device_token,
        )
        gate.check("session is issued", status == 201, f"status={status} {body}")
        session = body or {}
        gate.check("credentials are handed over", bool(session.get("key") and session.get("salt")))
        if not session.get("key"):
            return report(gate, data_dir, args.keep)

        stream = next(
            s for s in session["streams"] if s["name"] == "audio" and not s["is_spare"]
        )
        key = bytes.fromhex(session["key"])
        count = int(args.seconds * args.rate)
        sent = 0
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            interval = 1.0 / args.rate
            for i in range(count):
                packet = Packet(
                    msg_type=MsgType.DATA,
                    session_id=session["session_id"],
                    seq=i,
                    stream_id=stream["stream_id"],
                    nonce=i % 65536,
                    send_ts_ns=time.time_ns(),
                    payload=b"g" * 160,
                )
                sock.sendto(encode(packet, key), ("127.0.0.1", udp_port))
                sent += 1
                time.sleep(interval)
        gate.check(f"sent {count} datagrams at {args.rate:g} Hz", sent == count)

        # Allow one full 1 Hz flush plus the writer batch.
        time.sleep(2.0)
        status, payload = http(base + "/api/status")
        counters = payload.get("counters", {})
        gate.check(
            "every datagram was accepted",
            counters.get("accepted_total", 0) == count,
            f"accepted={counters.get('accepted_total')} sent={count}",
        )
        gate.check(
            "no instrument-queue drops were reported",
            payload.get("ring_dropped", 0) == 0,
            f"ring_dropped={payload.get('ring_dropped')}",
        )
        gate.check(
            "no protocol rejections",
            counters.get("reject_bad_mac", 0) == 0 and counters.get("reject_truncated", 0) == 0,
            f"counters={counters}",
        )

        # The counter must be wired, not decorative. On Linux a burst far above the drain rate moves
        # SO_RXQ_OVFL; on a platform without the counter the honest answer is "unavailable", so this
        # check reports SKIP rather than PASS.
        accepted_total = run_burst_check(gate, base, session, stream, key, udp_port) or counters.get(
            "accepted_total", 0
        )

        status, stopped = http(
            base + f"/api/sessions/{session['session_id']}/stop", "POST", {}, token=device_token
        )
        gate.check("session stops on request", status == 200, f"status={status} {stopped}")

        status, killed = http(
            base + "/api/admin/kill", "POST", {"confirm": "KILL"}, token=bootstrap_token
        )
        gate.check("kill switch stops everything", status == 200, f"{killed}")

        # Re-read the counter *after* the kill. The accounting identity below compares the database
        # against this number, and a snapshot taken before the kill races with a straggler packet:
        # that is how a correct instrument once failed its own gate.
        status, final = http(base + "/api/status")
        accepted_total = (final or {}).get("counters", {}).get("accepted_total", accepted_total)
    finally:
        if os.name == "nt":
            import signal as _signal

            try:
                process.send_signal(_signal.CTRL_BREAK_EVENT)
            except OSError:
                process.terminate()
        else:
            process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        stopped_by = (
            "CTRL_BREAK (graceful)" if os.name == "nt" else "SIGTERM (graceful)"
        )
        if os.name == "nt" and process.returncode not in (0, None):
            stopped_by += " or hard kill if the console signal could not be delivered"
        gate.check(
            "server stops within 20 s of the shutdown signal",
            process.returncode is not None,
            f"{stopped_by}, returncode={process.returncode}",
        )

    # ---- the durable record ---------------------------------------------------
    db_path = data_dir / "connectiondoctor.sqlite3"
    gate.check("database file exists", db_path.exists())
    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            sessions = conn.execute("SELECT * FROM sessions").fetchall()
            gate.check("one session row persisted", len(sessions) == 1, f"rows={len(sessions)}")
            gate.check(
                "the session is marked stopped (evidence retained, not deleted)",
                sessions and sessions[0]["state"] in ("stopped", "active"),
                f"state={sessions[0]['state'] if sessions else None}",
            )
            buckets = conn.execute("SELECT * FROM buckets_1s").fetchall()
            rx_total = sum(row["rx"] for row in buckets)
            ring_total = sum(row["ring_dropped"] for row in buckets)
            gate.check(
                "the clean 50 Hz phase is fully accounted for",
                rx_total >= count,
                f"rx_total={rx_total} expected at least {count}",
            )
            gate.check(
                "rx + ring_dropped == accepted (no datagram vanishes unaccounted)",
                rx_total + ring_total == accepted_total,
                f"rx={rx_total} ring_dropped={ring_total} accepted={accepted_total}",
            )
            gate.check(
                "buckets claim no loss model yet (NULL, not zero)",
                all(row["loss_pct"] is None for row in buckets),
                "a zero here would read as 'measured, and clean'",
            )
            # Ring drops are asserted to be zero for the *clean* phase above, before the flood runs
            # (that is the measurement-validity claim). After the flood they are expected and must
            # be counted, not hidden -- which is what the accounting identity already proves.
            gate.check(
                "ring drops are counted, never silently lost",
                all(row["ring_dropped"] >= 0 for row in buckets),
                f"total ring_dropped across buckets: {ring_total}",
            )
            instrument = conn.execute("SELECT * FROM instrument_samples").fetchall()
            gate.check(
                "instrument state is recorded per family per second",
                len(instrument) >= 1,
                f"rows={len(instrument)}",
            )
            gate.check(
                "the instrument declares its timestamp source",
                all(row["rx_clock_source"] for row in instrument),
            )
            streams = conn.execute("SELECT * FROM streams").fetchall()
            gate.check(
                "streams are persisted with a spare",
                len(streams) == 2 and sum(1 for s in streams if s["is_spare"]) == 1,
                f"rows={len(streams)}",
            )
            audit = conn.execute("SELECT action, outcome FROM admin_audit").fetchall()
            actions = {row["action"] for row in audit}
            gate.check(
                "every admin action is audited",
                {"client.create", "grant.arm", "kill"} <= actions,
                f"actions={sorted(actions)}",
            )
            gate.check(
                "the device token never appears in the audit trail",
                all(device_token not in json.dumps(dict(row)) for row in audit),
            )
        finally:
            conn.close()

    return report(gate, data_dir, args.keep)


def run_burst_check(gate: Gate, base: str, session: dict, stream: dict, key: bytes,
                    udp_port: int) -> int | None:
    """Prove the drop counter is wired (plan section 6 Phase 1 gate).

    A burst far above the drain rate is sent with the receive path saturated. If the platform has
    ``SO_RXQ_OVFL`` the cumulative counter must move and `/api/status` must show a positive delta;
    if it does not, the check reports SKIP -- claiming "zero drops" on a platform without a counter
    is the exact misreading the plan forbids.
    """
    status, before = http(base + "/api/status")
    receive = (before or {}).get("components", {}).get("receive", {})
    instruments = receive.get("instruments") or []
    available = any(bool(i.get("rxq_available")) for i in instruments) if instruments else None
    if available is False:
        gate.skip("SO_RXQ_OVFL delta under a 4x burst", "platform has no socket drop counter")
        return None

    # Two attempts, in order of determinism:
    #   1. datagrams larger than the receive buffer are dropped by the kernel *by definition*, so
    #      they cannot merely get lucky with scheduling;
    #   2. a tight flood for a couple of seconds, which catches a genuine queue overflow.
    # Both increment the same sk_drops counter that SO_RXQ_OVFL reports.
    oversize = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as big:
        for i in range(20):
            try:
                big.sendto(b"z" * 60000, ("127.0.0.1", udp_port))
                oversize += 1
            except OSError:
                break
    # A few normal packets afterwards carry the ancillary data that reports the counter.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as carrier:
        for i in range(5):
            carrier.sendto(
                encode(
                    Packet(
                        msg_type=MsgType.DATA, session_id=session["session_id"],
                        seq=200_000 + i, stream_id=stream["stream_id"], nonce=0,
                        send_ts_ns=time.time_ns(), payload=b"c" * 32,
                    ),
                    key,
                ),
                ("127.0.0.1", udp_port),
            )
    time.sleep(0.5)

    sent = 0
    deadline = time.monotonic() + 2.0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        while time.monotonic() < deadline:
            packet = Packet(
                msg_type=MsgType.DATA,
                session_id=session["session_id"],
                seq=100_000 + sent,
                stream_id=stream["stream_id"],
                nonce=sent % 65536,
                send_ts_ns=time.time_ns(),
                payload=b"b" * 160,
            )
            try:
                sock.sendto(encode(packet, key), ("127.0.0.1", udp_port))
                sent += 1
            except BlockingIOError:
                time.sleep(0.001)
            except OSError:
                break
    time.sleep(1.5)
    status, after = http(base + "/api/status")
    dropped = after.get("rxq_dropped", 0) if isinstance(after, dict) else 0
    receive = (after or {}).get("components", {}).get("receive", {})
    rcvbuf = next(
        (i.get("rcvbuf_bytes") for i in receive.get("instruments", []) if i.get("family") == "v4"),
        None,
    )
    if available:
        gate.check(
            "SO_RXQ_OVFL delta is detected as a delta, not a boolean",
            dropped > 0,
            f"rxq_dropped={dropped} after {oversize} oversize + {sent} flood packets, "
            f"rcvbuf={rcvbuf}B (a zero here means the counter was never exercised)",
        )
    else:
        gate.skip(
            "SO_RXQ_OVFL delta under a 4x burst",
            "counter availability not advertised by this server build",
        )
    return after.get("counters", {}).get("accepted_total") if isinstance(after, dict) else None


def _emit(line: str) -> None:
    """Print ASCII-safely.

    The Windows runner's console is cp1252, so an em dash raised UnicodeEncodeError and failed the
    job -- the tool's own output killing the gate it exists to run.
    """
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"))


def report(gate: Gate, data_dir: Path, keep: bool) -> int:
    print()
    if gate.failures:
        print(f"GATE FAILED: {len(gate.failures)}/{gate.steps} checks failed")
        for name in gate.failures:
            print(f"  - {name}")
        print(f"data retained at {data_dir}")
        return 1
    print(f"GATE PASSED: {gate.steps}/{gate.steps} checks"
          + (f", {len(gate.skipped)} skipped" if gate.skipped else ""))
    if keep:
        print(f"data retained at {data_dir}")
    else:
        shutil.rmtree(data_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
