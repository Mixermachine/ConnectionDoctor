"""Batched, off-loop SQLite writer.

The rule from plan §2 is that the receive path never awaits disk or network. So every write from
the event loop is a ``submit()`` that either lands in a bounded queue or is *counted as dropped* —
it never blocks, and it never silently disappears either: `writer_dropped` is in ``/api/status``
and poisons the integrity gate for the affected interval.
"""

from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

log = logging.getLogger("connectiondoctor.storage.writer")


@dataclass(slots=True)
class _Item:
    sql: str
    params: Sequence[Any]
    seq: int = 0


class Writer:
    """A single thread owning its own connection and a bounded queue."""

    def __init__(
        self,
        db_path: str,
        *,
        queue_max: int = 20_000,
        batch_max: int = 500,
        flush_interval_ms: int = 250,
        busy_timeout_ms: int = 10_000,
        on_drop: Any | None = None,
    ) -> None:
        self._db_path = db_path
        self._queue: queue.Queue[_Item | None] = queue.Queue(maxsize=queue_max)
        self._batch_max = batch_max
        self._flush_interval = flush_interval_ms / 1000
        self._busy_timeout_ms = busy_timeout_ms
        self._on_drop = on_drop

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # Sequence bookkeeping for flush. `queue.empty()` was the old completion test, and it is not
        # one: the worker dequeues an item BEFORE committing it, so under load the queue is empty while
        # the last rows are still in flight. That made `flush()` -- and every test and shutdown path
        # built on it -- report "everything is written" a moment before it was. Found by a CI failure
        # (`session is None`) that passed three times locally.
        self._seq_lock = threading.Lock()
        self._submitted = 0
        self._committed = 0

        self.written = 0
        self.errors = 0
        self.dropped = 0
        self.batches = 0
        self.last_error: str | None = None

    # -- lifecycle -------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="cd-writer", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        if self._thread is None:
            return
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            # Make room for the sentinel; losing one queued row is better than never stopping.
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(None)
            except (queue.Empty, queue.Full):
                pass
        self._thread.join(timeout)
        self._thread = None

    # -- producing -------------------------------------------------------------
    def submit(self, sql: str, params: Sequence[Any] = ()) -> bool:
        """Enqueue a write. Returns False when the queue is full (counted, never blocked)."""
        with self._seq_lock:
            self._submitted += 1
            seq = self._submitted
        try:
            self._queue.put_nowait(_Item(sql, params, seq))
            return True
        except queue.Full:
            with self._seq_lock:
                # A dropped row will never be committed, so the sequence must not wait for it.
                self._committed = max(self._committed, seq)
            self.dropped += 1
            if self._on_drop is not None:
                try:
                    self._on_drop(1)
                except Exception:  # pragma: no cover
                    pass
            if self.dropped in (1, 10, 100, 1000) or self.dropped % 10000 == 0:
                log.error(
                    "writer queue full: %d rows dropped so far; measurement is degraded",
                    self.dropped,
                )
            return False

    def submit_many(self, items: Iterable[tuple[str, Sequence[Any]]]) -> int:
        accepted = 0
        for sql, params in items:
            if self.submit(sql, params):
                accepted += 1
        return accepted

    @property
    def depth(self) -> int:
        return self._queue.qsize()

    # -- consuming -------------------------------------------------------------
    def _run(self) -> None:
        conn = sqlite3.connect(
            self._db_path, timeout=self._busy_timeout_ms / 1000, isolation_level=None
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=%d" % self._busy_timeout_ms)
        try:
            while True:
                batch = self._collect()
                if batch is None:
                    break
                if batch:
                    self._apply(conn, batch)
            # Drain anything left after the sentinel.
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    self._apply(conn, [item])
        finally:
            conn.close()

    def _collect(self) -> list[_Item] | None:
        """Block for the first item, then top up to ``batch_max`` until a deadline."""
        try:
            first = self._queue.get(timeout=self._flush_interval)
        except queue.Empty:
            return []
        if first is None:
            return None
        batch = [first]
        deadline = time.monotonic() + self._flush_interval
        while len(batch) < self._batch_max:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self._stop.set()
                break
            batch.append(item)
            if time.monotonic() >= deadline:
                break
        return batch

    def _apply(self, conn: sqlite3.Connection, batch: list[_Item]) -> None:
        with self._lock:
            try:
                conn.execute("BEGIN")
                for item in batch:
                    conn.execute(item.sql, item.params)
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self.errors += 1
                self.last_error = str(exc)
                log.error("writer batch failed (%d rows), retrying row by row: %s", len(batch), exc)
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                # One malformed row must not discard the measurements batched with it.
                self._apply_one_by_one(conn, batch)
                # Rejected rows are DONE: flush must not wait for a row that will never commit.
                self._mark_committed(batch)
                return
            self.written += len(batch)
            self._mark_committed(batch)
            self.batches += 1

    def _apply_one_by_one(self, conn: sqlite3.Connection, batch: list[_Item]) -> None:
        for item in batch:
            try:
                conn.execute("BEGIN")
                conn.execute(item.sql, item.params)
                conn.execute("COMMIT")
                self.written += 1
                self._mark_committed([item])
            except sqlite3.Error as exc:
                self.errors += 1
                self.last_error = str(exc)
                log.error("writer rejected a statement: %s", exc)
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                self._mark_committed([item])

    def _mark_committed(self, items: Sequence[_Item]) -> None:
        """Record that these rows are finished, whether they were stored or rejected."""
        if not items:
            return
        highest = max(item.seq for item in items)
        with self._seq_lock:
            if highest > self._committed:
                self._committed = highest

    def stats(self) -> dict[str, int | str | None]:
        return {
            "written": self.written,
            "errors": self.errors,
            "dropped": self.dropped,
            "batches": self.batches,
            "depth": self.depth,
            "last_error": self.last_error,
        }

    # -- synchronous helpers (tests, shutdown) ---------------------------------
    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until every row submitted BEFORE this call has been committed or rejected.

        Not `queue.empty()`: the worker removes an item before it writes it, so an empty queue means
        "nothing waiting", not "everything stored". Returns False on timeout -- and False is a real
        signal, so callers that assert on it now assert something true.
        """
        with self._seq_lock:
            target = self._submitted
            if self._committed >= target:
                return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._seq_lock:
                if self._committed >= target:
                    return True
            time.sleep(0.005)
        with self._seq_lock:
            return self._committed >= target
