"""The core promise, end to end, through the shipping sender.

Everything else in the suite tests a piece. This tests the sentence the project is built on: *if we
stop sending, the verdict says so.* Not the matrix harness, not a fixture — the real `SenderEngine`
with `demo_drop`, a real socket, the real ledger, and the real composed verdict.

The failure this prevents is the one in PROJECT-BRIEF §5: an instrument that reports the network when
it was itself silent. A tool that gets that wrong is worse than no tool, because the wrong answer looks
exactly like the right one.
"""

from __future__ import annotations

import json
import socket
import threading
import time

from client.connectiondoctor_agent.sender import SenderConfig, SenderEngine
from src.analysis.compose import analyze_cell_evidence

KEY = b"k" * 32
STREAMS = [
    {"stream_id": 1, "name": "audio", "families": ["v4"], "rate_hz": 50, "pkt_size": 160,
     "echo_policy": "none", "is_spare": False},
]


def run_engine(tmp_path, *, duration_s: float, demo_drop_s: float):
    """Run the real engine against a real socket and return the ledger plus what arrived."""
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.settimeout(0.05)
    port = sink.getsockname()[1]
    arrivals: list[float] = []
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set():
            try:
                sink.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            arrivals.append(time.time())

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    ledger_path = str(tmp_path / "send.jsonl")
    engine = SenderEngine(
        session_id=1,
        key=KEY,
        streams=STREAMS,
        config=SenderConfig(
            host="127.0.0.1", port_v4=port, port_v6=port, families=("v4",),
            rate_hz=50, echo=False, demo_drop_s=demo_drop_s, ledger_path=ledger_path,
        ),
    )
    engine.start()
    time.sleep(duration_s)
    engine.stop()
    stop.set()
    reader.join(timeout=2.0)
    sink.close()
    return ledger_path, arrivals


def read_ledger(path: str) -> dict:
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    return {
        "sends": [r for r in rows if r.get("t") == "send"],
        "echoes": [r for r in rows if r.get("t") == "echo"],
        "stalls": [],
        "missing": False,
        "closed": any(r.get("t") == "close" for r in rows),
    }


def buckets_from(arrivals: list[float]) -> list[dict]:
    """What the server would have recorded: one bucket per wall-clock second."""
    per_second: dict[int, int] = {}
    for stamp in arrivals:
        second = int(stamp)
        per_second[second] = per_second.get(second, 0) + 1
    if not per_second:
        return []
    first = min(per_second)
    return [
        {"bucket_ts": second, "stream_id": 1, "family": "v4", "direction": "up",
         "rx": count, "expected": 0, "ring_dropped": 0, "rxq_dropped": 0}
        for second, count in sorted(per_second.items())
        if second >= first
    ]


def test_a_suppressed_sender_is_attributed_to_us_not_to_the_path(tmp_path) -> None:
    """The whole point of the project, exercised through the code that ships."""
    ledger_path, arrivals = run_engine(tmp_path, duration_s=6.0, demo_drop_s=2.0)
    ledger = read_ledger(ledger_path)
    assert ledger["closed"] is True, "a suppressed run still closes its ledger"
    assert ledger["sends"], "the engine must have sent something"

    verdict = analyze_cell_evidence(
        cell_id="suppressed",
        ledger=ledger,
        server_analysis={"buckets_1s": buckets_from(arrivals)},
        families=["v4"],
    )

    assert verdict["attributed"] is True, verdict
    assert verdict["axis_a"] == "client-send-stall", (
        f"a silence we created was attributed to {verdict['axis_a']!r}"
    )
    assert any("hole" in note for note in verdict.get("notes") or []), (
        "the verdict must say why: a hole in our own send ledger"
    )
    assert "loss" not in json.dumps(verdict).lower()


def test_an_unsuppressed_run_of_the_same_length_attributes_nothing(tmp_path) -> None:
    """The control: without the pause, the same code path must stay quiet.

    Without this, the test above could pass because the analyser blames us for everything.
    """
    ledger_path, arrivals = run_engine(tmp_path, duration_s=6.0, demo_drop_s=0.0)
    ledger = read_ledger(ledger_path)
    assert ledger["closed"] is True

    verdict = analyze_cell_evidence(
        cell_id="clean",
        ledger=ledger,
        server_analysis={"buckets_1s": buckets_from(arrivals)},
        families=["v4"],
    )
    assert verdict["attributed"] is False, verdict
    # The quiet answer is the short-circuit payload: it has no axis at all, which is stronger than an
    # axis of None -- there is nothing to report, rather than something reported as unknown.
    assert "axis_a" not in verdict
    assert "no residual deficit" in verdict["reason"]
