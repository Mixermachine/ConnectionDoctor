"""The agent's send engine: one socket per family, paced per stream, with a suppression hook.

It wraps the send engine the matrix harness already exercises (`tools.matrix.client`), rather than
re-implementing packet building. Two implementations of "build a datagram and pace it" is exactly how
the client and the harness drift apart, and the harness's version is the one with tests for strict
family binding and stall honesty.

**Layering debt, stated rather than hidden:** a shipped client importing from `tools/` is wrong for
packaging. `tools/matrix/client.py` must move into this package before the agent is distributed. It is
not moved now because doing so would touch every matrix test for no behavioural gain, and a half-moved
module is worse than a documented one.

`demo_drop` is the gate's instrument: it suppresses sending for a fixed number of seconds *while the
process stays alive and the ledger stays open*. That is what must produce `client-send-stall`
downstream, and it is deliberately different from killing the sender, which must produce
`insufficient-attribution` because the ledger stops without a closing marker.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable

from tools.matrix.client import Ledger, MatrixClient, StreamSpec


@dataclass(slots=True)
class SenderConfig:
    host: str
    port_v4: int
    port_v6: int
    families: tuple[str, ...] = ("v4", "v6")
    rate_hz: float = 50.0
    pkt_size: int = 160
    echo: bool = True
    demo_drop_s: float = 0.0
    ledger_path: str = "send.jsonl"


class SenderEngine:
    """Implements the supervisor's `Sender` protocol."""

    def __init__(
        self,
        *,
        session_id: int,
        key: bytes,
        streams: list[dict[str, Any]],
        config: SenderConfig,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.session_id = session_id
        self.key = key
        self.config = config
        self.clock = clock
        self.sleeper = sleeper
        self.started_at: float | None = None
        # Long enough to outlive any planned session; stop() is what ends it.
        self._run_seconds: float = 24 * 3600.0
        self.suppressed_from: float | None = None
        self.suppressed_until: float | None = None
        self._ledger: Ledger | None = None
        self._clients: dict[str, MatrixClient] = {}
        self._threads: list[threading.Thread] = []
        self._streams = self._plan(streams)

    def _plan(self, issued: list[dict[str, Any]]) -> list[StreamSpec]:
        """Use the server's stream plan, skipping spares: a spare is failover, not traffic."""
        out: list[StreamSpec] = []
        for stream in issued:
            if stream.get("is_spare"):
                continue
            families = tuple(stream.get("families") or self.config.families)
            out.append(
                StreamSpec(
                    stream_id=int(stream["stream_id"]),
                    name=str(stream.get("name") or "audio"),
                    families=families,
                    rate_hz=float(stream.get("rate_hz") or self.config.rate_hz),
                    pkt_size=int(stream.get("pkt_size") or self.config.pkt_size),
                    echo_policy=str(stream.get("echo_policy") or ("all" if self.config.echo else "none")),
                )
            )
        if not out:
            # A session with no usable stream is a server bug, not a reason to send nothing quietly.
            raise ValueError("the issued session contains no non-spare stream")
        return out

    # -- lifecycle -------------------------------------------------------------
    def start(self) -> None:
        # One ledger file per run. Appending across runs made a 25 s run report a 184 s hole,
        # because the "hole" spanned the gap between two sessions. The previous file is kept as
        # `.prev` rather than deleted: it is evidence, just not evidence about this run.
        path = Path(self.config.ledger_path)
        if path.exists():
            os.replace(path, path.with_suffix(path.suffix + f".{int(time.time())}.prev"))
        self._ledger = Ledger(self.config.ledger_path, flush_every=100)
        self._ledger.__enter__()
        self.started_at = self.clock()
        if self.config.demo_drop_s:
            # Warm-up first, then the gap, then resume: the silence must sit BETWEEN two stretches
            # of sending, or a timeline comparison cannot see it at all.
            self.suppressed_from = self.started_at + 2.0
            self.suppressed_until = self.suppressed_from + self.config.demo_drop_s
        for family in self.config.families:
            port = self.config.port_v4 if family == "v4" else self.config.port_v6
            client = MatrixClient(
                key=self.key,
                streams=[s for s in self._streams if family in s.families],
                host=self.config.host,
                port=port,
                ledger=self._ledger,
                clock=self.clock,
                sleeper=self.sleeper,
            )
            client.session_id = self.session_id
            client.bind((family,))
            if self.suppressed_until is not None:
                client.suppress_until = self.suppressed_until
                client.suppress_from = self.suppressed_from
            self._clients[family] = client

        # Sending happens in threads, because the supervisor owns the 1 Hz state loop. The threads
        # run until stop() closes the clients; `client.run` returns when its stop flag is set.
        for family, client in self._clients.items():
            thread = threading.Thread(
                target=client.run, args=(self._run_seconds,), name=f"send-{family}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        for client in self._clients.values():
            client.close()  # sets the client's stop flag, so its run() returns
        for thread in self._threads:
            thread.join(timeout=5.0)
        self._threads.clear()
        self._clients.clear()
        if self._ledger is not None:
            self._ledger.__exit__(None, None, None)
            self._ledger = None

    def stats(self) -> dict[str, Any]:
        families: dict[str, Any] = {}
        for family, client in self._clients.items():
            client_stats = client.stats()
            families[family] = client_stats["families"].get(family, {})
        return {
            "families": families,
            "suppressed": self.suppressed_until is not None,
            "demo_drop_s": self.config.demo_drop_s,
            "elapsed_s": round(self.clock() - self.started_at, 3) if self.started_at else 0.0,
        }


def engine_factory(config: SenderConfig) -> Callable[[Any], SenderEngine]:
    """Adapt the supervisor's `sender_factory(issued)` signature."""

    def build(issued: Any) -> SenderEngine:
        return SenderEngine(
            session_id=issued.session_id,
            key=issued.key,
            streams=issued.streams,
            config=config,
        )

    return build
