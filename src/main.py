"""Entry point: wire storage, admission, UDP ingest and the HTTP API, then shut down cleanly.

Shutdown order is the same one Phase 7 relies on: stop accepting (HTTP first, so probes fail before
measurement does) → stop the UDP receive path → drain the rings → flush the counters and the writer
→ close SQLite. ``terminationGracePeriodSeconds: 45`` exists because of it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import time

from aiohttp import web

from config.settings import ConfigError, settings
from src.analysis.counters import BucketCounter, InstrumentLedger
from src.api import routes_sessions
from src.api.server import create_app
from src.logging_config import setup_logging
from src.services.clients import ClientRegistry
from src.services.manager import SessionService
from src.services.sessions import Admission
from src.state import STATE
from src.storage.db import init_db
from src.storage.repository import Repository
from src.storage.writer import Writer
from src.udp.pinning import PinTable
from src.udp.echo import EchoSender
from src.udp.receiver import Ingest, ReceiverLoop
from src.udp.rings import RingSet

log = logging.getLogger("connectiondoctor")

DRAIN_INTERVAL_S = 0.2
FLUSH_INTERVAL_S = 1.0


class Server:
    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[None]] = []
        self._runner: web.AppRunner | None = None
        self._stop = asyncio.Event()
        self._closers: list = []

        self.writer: Writer | None = None
        self.registry: ClientRegistry | None = None
        self.repository: Repository | None = None
        self.service: SessionService | None = None
        self.ingest: Ingest | None = None
        self.receiver: ReceiverLoop | None = None
        self.rings = RingSet()
        self.pins = PinTable()
        self.counters = BucketCounter(writer=None)
        self.ledger = InstrumentLedger(writer=None)

    # -- lifecycle -------------------------------------------------------------
    def add_task(self, coro, name: str) -> None:
        self._tasks.append(asyncio.create_task(coro, name=name))

    def add_closer(self, closer) -> None:
        self._closers.append(closer)

    async def start_services(self) -> None:
        settings.ensure_dirs()
        init_db(settings.db_path, busy_timeout_ms=settings.db_busy_timeout_ms).close()

        self.writer = Writer(
            str(settings.db_path),
            queue_max=settings.writer_queue_max,
            batch_max=settings.writer_batch_max,
            flush_interval_ms=settings.writer_flush_interval_ms,
            busy_timeout_ms=settings.db_busy_timeout_ms,
            on_drop=lambda n: STATE.incr("writer_dropped", n),
        )
        self.writer.start()
        self.counters.writer = self.writer
        self.ledger.writer = self.writer

        self.registry = ClientRegistry(
            str(settings.db_path), bootstrap_admin_sha256=settings.bootstrap_admin_sha256
        )

        master_key = self._master_key()
        admission = Admission(max_sessions_global=settings.max_sessions_global)
        self.service = SessionService(
            admission=admission,
            writer=self.writer,
            master_key=master_key,
            on_issue=self._on_session_issue,
            on_stop=self._on_session_stop,
        )

        self.ingest = Ingest(
            service=self.service,
            rings=self.rings,
            pins=self.pins,
            counters=self.counters,
            state=STATE,
            ledger=self.ledger,
            replay_window=settings.replay_window,
            on_source_change=self._on_source_change,
        )

        STATE.extra["version"] = settings.version
        STATE.extra["build_sha"] = settings.build_sha
        STATE.extra["data_dir"] = str(settings.data_dir)
        STATE.register_depth("writer_queue", lambda: float(self.writer.depth if self.writer else 0))
        STATE.register_depth("rings", lambda: float(self.rings.depth()))
        STATE.register_depth("counter_seconds", lambda: float(len(self.counters.pending())))
        STATE.providers["receive"] = lambda: {
            **(self.ingest.report() if self.ingest else {}),
            "receiver": self.receiver.report() if self.receiver else None,
        }
        STATE.providers["analysis"] = lambda: {
            "counters": self.counters.pending(),
            "ledger": self.ledger.totals(),
        }
        STATE.providers["writer"] = lambda: self.writer.stats() if self.writer else {}
        STATE.admission_state = "closed"

        if settings.admit_all:
            grant = admission.arm(
                ttl_s=settings.default_grant_ttl_s,
                max_sessions=settings.max_sessions_per_grant,
                byte_budget=settings.session_byte_budget,
                allowed_modes=("audio", "video", "control", "ws", "soak", "mapping", "load"),
                allow_soak=True,
                created_by="CD_ADMIT_ALL",
            )
            STATE.admission_state = "armed"
            self.registry.audit(
                actor="system",
                actor_kind="system",
                action="grant.arm",
                target=grant.grant_id,
                detail={"source": "CD_ADMIT_ALL (local development only)"},
            )
            log.warning(
                "CD_ADMIT_ALL is set: auto-armed a permissive grant %s for %ss "
                "(loopback bind only)",
                grant.grant_id,
                grant.ttl_s,
            )

        if settings.udp_enabled:
            # The downlink shares the ingest sockets (same source port, no second bind). It is
            # constructed before the loop so `Ingest` can queue replies from the moment the first
            # session is accepted.
            self.echo = EchoSender(state=STATE, max_hz=settings.echo_max_hz)
            self.ingest.echo = self.echo
            STATE.register_depth("echo_queue", lambda: float(self.echo.depth))
            self.receiver = ReceiverLoop(
                ingest=self.ingest,
                host=settings.udp_host,
                port=settings.udp_port,
                v6_enabled=settings.udp_v6_enabled,
                rcvbuf=settings.udp_rcvbuf,
                echo=self.echo,
            )
            try:
                self.receiver.start()
            except OSError as exc:
                log.error("UDP ingest could not bind :%d: %s", settings.udp_port, exc)

    def _master_key(self) -> bytes:
        if settings.hmac_secret:
            return settings.hmac_secret.encode("utf-8")
        # Development only: an ephemeral key means registrations do not survive a restart, which is
        # a documented consequence rather than a silent one.
        import secrets

        log.warning("CD_HMAC_SECRET is unset - using an ephemeral master key for this process")
        return secrets.token_bytes(32)

    def _on_source_change(self, pkt, pin) -> None:
        log.warning(
            "source change on session %016x stream %d %s (pinned %s:%d, now %s:%d, in_pause=%s)",
            pkt.session_id,
            pkt.stream_id,
            pin.pin.family,
            pin.pin.src_ip,
            pin.pin.src_port,
            "changed",
            pin.pin.src_port,
            pin.paused,
        )

    async def start_http(self) -> None:
        if not settings.api_enabled:
            log.info("HTTP API disabled by configuration")
            return
        app = create_app(routes_sessions.ROUTES)
        app["server"] = self
        app["registry"] = self.registry
        app["sessions"] = self.service
        app["state"] = STATE
        # The console's server view reads this. It was never set here, so the route answered 500 on a
        # real process while passing its own test -- the test injected the key the app forgot.
        app["settings"] = settings
        app["ingest"] = self.ingest
        # One read-only connection for the API. WAL means a reader never blocks the writer, and a
        # separate connection means an API query cannot be serialised behind a write batch.
        if self.repository is None:
            self.repository = Repository(
                str(settings.db_path), busy_timeout_ms=settings.db_busy_timeout_ms
            )
        app["repository"] = self.repository
        app["on_kill"] = self._on_kill
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host=settings.api_host, port=settings.api_port)
        await site.start()
        log.info("HTTP API listening on http://%s:%s", settings.api_host, settings.api_port)

    # -- session lifecycle hooks ----------------------------------------------
    def _on_session_issue(self, session) -> None:
        """Make the new session's key live for ingest before the HTTP response leaves."""
        if self.ingest is not None:
            self.ingest.track(session)

    def _on_session_stop(self, session_id: int) -> None:
        if self.ingest is not None:
            # Gaps are collected BEFORE forget_session, because forgetting drops the plan the gap
            # rows need (mode name, nominal spacing). Writing them here is off the receive path: the
            # tracker only did arithmetic while packets arrived.
            self._persist_gaps(session_id)
            self.ingest.forget_session(session_id)
        self.pins.forget_session(session_id)

    def _persist_gaps(self, session_id: int) -> None:
        """Write the session's detected gaps once, at stop.

        Before this existed `gap_events` was never written, so every session's gap list was empty and
        any screen showing `0 gaps` was asserting something no code had measured.
        """
        if self.ingest is None or self.writer is None:
            return
        try:
            rows = self.ingest.take_gaps(session_id)
        except Exception:  # never let evidence collection break session teardown
            log.exception("gap collection failed for session %016x", session_id)
            return
        from src.storage.repository import q_insert_gap

        for row in rows:
            try:
                self.writer.submit(*q_insert_gap(row=row))
            except Exception:
                log.exception("could not queue a gap row for session %016x", session_id)
        if rows:
            log.info("recorded %d gap(s) for session %016x", len(rows), session_id)

    def _on_kill(self) -> None:
        # The service already invoked on_stop for every session; this only fixes the visible state.
        STATE.admission_state = "closed"

    # -- periodic tasks --------------------------------------------------------
    async def drain_loop(self) -> None:
        """Move samples out of the rings into 1 Hz counts. Never blocks on I/O."""
        while True:
            await asyncio.sleep(DRAIN_INTERVAL_S)
            try:
                for (session_id, stream_id, family), samples in self.rings.drain_all():
                    self.counters.add_samples(
                        session_id=session_id,
                        stream_id=stream_id,
                        family=family,
                        samples=samples,
                    )
            except Exception:  # pragma: no cover - the loop must survive a bad batch
                log.exception("drain loop error")

    async def flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            try:
                self.counters.flush()
                self.ledger.flush()
            except Exception:  # pragma: no cover
                log.exception("flush loop error")

    async def retention_loop(self) -> None:
        """Prune by age and size once an hour.

        An hour, not a minute: retention is housekeeping, and a timer that fires often enough to be
        noticed is a timer that will eventually fire in the middle of the thing being measured. The
        prune never touches an active session, so a long run cannot be truncated by it.
        """
        from src.services.retention import Policy, apply as apply_prune

        interval = max(60.0, float(getattr(settings, "retention_interval_s", 3600.0)))
        while True:
            await asyncio.sleep(interval)
            repository = getattr(self, "repository", None)
            if repository is None:
                continue
            try:
                policy = Policy(
                    retention_days=float(settings.retention_days),
                    retention_bytes=int(settings.retention_bytes),
                )
                result = apply_prune(repository._conn, policy)
                if result["deleted_sessions"]:
                    log.info(
                        "retention: %d session(s) pruned (%d by age, %d by size), live %d B",
                        result["deleted_sessions"],
                        result["deleted_by_age"],
                        result["deleted_by_size"],
                        result["live_bytes_after"],
                    )
            except Exception:  # pragma: no cover - housekeeping must not stop the service
                log.exception("retention loop error")

    async def expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.service is None:
                continue
            expired = self.service.expire_sessions()
            for session_id in expired:
                log.info("session %016x expired", session_id)
                if self.ingest is not None:
                    self.ingest.forget_session(session_id)
                self.pins.forget_session(session_id)
            if self.registry is not None and self.service.admission.requests:
                self.service.admission._expire()
            STATE.admission_state = (
                "armed" if self.service.admission.armed else "closed"
            )

    # -- shutdown --------------------------------------------------------------
    async def shutdown(self) -> None:
        log.info("shutting down")
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.receiver is not None:
            self.receiver.stop()
        # Final drain so the last partial second is not silently lost.
        try:
            for (session_id, stream_id, family), samples in self.rings.drain_all():
                self.counters.add_samples(
                    session_id=session_id, stream_id=stream_id, family=family, samples=samples
                )
            pending_before = self.counters.pending()
            n = self.counters.flush(before_s=int(time.time()) + 1)
            log.info(
                "final counter flush: pending=%s flushed_rows=%d ring_depth=%d",
                pending_before, n, self.rings.depth(),
            )
            self.ledger.flush(before_s=int(time.time()) + 1)
        except Exception:
            log.exception("final drain failed")
        if self.writer is not None:
            self.writer.stop()
            log.info("writer stats: %s", self.writer.stats())
        if self.registry is not None:
            self.registry.close()
        if self.repository is not None:
            self.repository.close()
            self.repository = None
        for closer in reversed(self._closers):
            with contextlib.suppress(Exception):
                await closer()
        log.info("shutdown complete")

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        # SIGBREAK is the only graceful stop Windows can deliver to a console process (there is no
        # SIGTERM), so a controlled shutdown must be able to arrive that way.
        handled = [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGBREAK"):
            handled.append(signal.SIGBREAK)
        for sig in handled:
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except (NotImplementedError, AttributeError, ValueError):
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(self._stop.set))
        await self.start_services()
        if settings.udp_enabled:
            self.add_task(self.drain_loop(), "cd-drain")
            self.add_task(self.flush_loop(), "cd-flush")
            self.add_task(self.expiry_loop(), "cd-expiry")
            self.add_task(self.retention_loop(), "cd-retention")
        await self.start_http()
        await self._stop.wait()
        await self.shutdown()


async def _amain() -> int:
    setup_logging()
    warnings = settings.validate_startup()
    for message in warnings:
        log.warning(message)

    log.info(
        "ConnectionDoctor %s starting (env=%s, api=%s:%s, udp=%s:%s)",
        settings.version,
        settings.environment,
        settings.api_host,
        settings.api_port,
        settings.udp_host,
        settings.udp_port,
    )
    await Server().run()
    return 0


def main() -> int:
    try:
        return asyncio.run(_amain())
    except ConfigError as exc:
        print(f"fatal configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
